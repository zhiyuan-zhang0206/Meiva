from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatResult

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.inbox.quote import HostMessageQuote
from base.api_contracts.conversation.timeline.timeline_v4 import (
    ItemDeltaFrame,
    ItemUpsertFrame,
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.arp.commands import HarnessInput
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    TextBlockCompleted,
    TextDelta,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.api_contracts.harness.arp.jsonl import MeivaPrompt, dump_command
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.fakes import clock_at
from base.clock.tests.seeded_rng import seeded_rng
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    request_body,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.usage.reading import UsageReading
from meiva_harness.lm.usage_reading import reading_kwargs
from meiva_harness.process import run_harness
from meiva_harness.tests.spec_fixture import make_launch_spec
from mmhr.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from mmhr.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from mmhr.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.interactions.quote_admission import valid_host_quote
from mmhr.agent_host.invocation.host_runtime.notifications.snapshot import (
    HostNotifications,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import LaneRecords
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.live_timeline import LiveTimeline
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.startup import (
    record_observations,
)
from mmhr.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationReplay,
    ConversationStreams,
)
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from mmhr.agent_host.invocation.projected_turn import ProviderTurn, observe_meiva_turn
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    TurnEvidencePlan,
    write_projection,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from mmhr.agent_host.invocation.settlement.turn_rows import (
    attach_projected_reply_publication,
)
from mmhr.agent_host.invocation.tests.record_projection import store_scan
from mmhr.browser_http.notification_wire import NotificationSnapshot, unread_tag
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.peer_contract.tests.ids import CLUSTER
from mmhr.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from mmhr.domain.to_user.delivery.sqlite_store import (
    append_inline_publication,
    latest_publication_seq,
)

_USER = OriginPrincipal("user:fixture")
_AGENT = UUID("0190a000-0000-7000-8000-000000000101")
_CLAUDE_SESSION = "00000000-0000-4000-9000-00000000f01d"
_CODEX_SESSION = str(UUID(int=1))
_CODEX_TURN = str(UUID(int=2))
_AGY_SESSION = "00000000-0000-4000-8000-00000000f010"
_NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _fixed_now() -> datetime:
    return _NOW


def _writes(root: Path, agent: UUID = _AGENT) -> HostLocalWrites:
    root = root.resolve()
    (root / str(agent)).mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        root,
        root / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        2,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _principal, target: target == agent, _NoWake())
    writes.activate(agent)
    record_hosted(writes.node.host_db, agent)
    return writes


def _notifications(
    writes: HostLocalWrites,
    projection: ProjectionReader,
    agent: UUID = _AGENT,
) -> HostNotifications:
    return HostNotifications(
        writes,
        lambda: (agent,),
        lambda _agent: True,
        lambda _agent: "Builder",
        lambda _agent: 7,
        projection,
    )


async def _snapshot(
    writes: HostLocalWrites, projection: ProjectionReader, agent: UUID = _AGENT
) -> NotificationSnapshot:
    return await _notifications(writes, projection, agent).snapshot()


def _receipt(writes: HostLocalWrites, key: str, agent: UUID = _AGENT):
    return writes.accept(
        InboundRequest(agent, _USER, OperationKey(key), InboxKind.USER, "question")
    ).receipt


def _claude_row(
    kind: str,
    uuid: str,
    parent: str | None,
    text: str,
    *,
    message_id: str = "",
) -> dict[str, object]:
    message: dict[str, object] = {"role": kind, "content": [{"type": "text", "text": text}]}
    if kind == "assistant":
        message |= {
            "id": message_id,
            "model": "claude-sonnet-5-5",
            "stop_reason": "end_turn",
        }
    return {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": _CLAUDE_SESSION,
        "isSidechain": False,
        "timestamp": "2026-12-17T00:00:00Z",
        "message": message,
    }


def _claude_record(home: Path, workspace: Path, answer: str, *, key: str) -> None:
    path = project_record_path(home, workspace, _CLAUDE_SESSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        _claude_row("user", key_uuid(key), None, "question"),
        _claude_row(
            "assistant",
            "final-row",
            key_uuid(key),
            f"MEIVA_DISPLAY_TO_USER\n{answer}",
            message_id="msg-final",
        ),
    ]
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


async def test_preview_resolves_claude_codex_and_antigravity_projected_replies(
    tmp_path: Path,
) -> None:
    cases = ("claude_code", "codex", "antigravity")
    for harness in cases:
        label = harness.replace("_", " ")
        root = tmp_path / harness
        root.mkdir()
        writes = _writes(root)
        workspace = root / "work"
        workspace.mkdir()
        home = root / "provider-home"
        home.mkdir()
        receipt = _receipt(writes, f"{harness}-input")
        key = receipt.inbox_operation_id
        if harness == "claude_code":
            _claude_record(home, workspace, f"{label} **preview**", key=key)
            session = _CLAUDE_SESSION
        elif harness == "codex":
            path = (
                home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_CODEX_SESSION}.jsonl"
            )
            path.parent.mkdir(parents=True)
            rows = [
                {
                    "type": "session_meta",
                    "timestamp": "2026-12-12T00:00:00Z",
                    "payload": {"id": _CODEX_SESSION},
                },
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-12T00:00:00Z",
                    "payload": {
                        "type": "task_started",
                        "root_turn_id": _CODEX_TURN,
                        "turn_id": _CODEX_TURN,
                        "turn_attribution": {
                            "turn_id": _CODEX_TURN,
                            "root_turn_id": _CODEX_TURN,
                            "parent_turn_id": None,
                            "turn_trigger": None,
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-12T00:00:00Z",
                    "payload": {
                        "type": "item_completed",
                        "started_at_ms": 1,
                        "completed_at_ms": 2,
                        "turn_id": _CODEX_TURN,
                        "thread_id": _CODEX_SESSION,
                        "item": {
                            "type": "UserMessage",
                            "id": "input-1",
                            "client_id": key,
                            "content": [{"type": "text", "text": "question"}],
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-12T00:00:00Z",
                    "payload": {
                        "type": "item_completed",
                        "started_at_ms": 3,
                        "completed_at_ms": 4,
                        "turn_id": _CODEX_TURN,
                        "thread_id": _CODEX_SESSION,
                        "item": {
                            "type": "AgentMessage",
                            "id": "reply-1",
                            "phase": "final_answer",
                            "content": [{"type": "Text", "text": f"{label} preview"}],
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-12T00:00:00Z",
                    "payload": {
                        "type": "task_complete",
                        "turn_id": _CODEX_TURN,
                        "root_turn_id": _CODEX_TURN,
                        "last_agent_message": f"MEIVA_DISPLAY_TO_USER\n{label} **preview**",
                    },
                },
            ]
            _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            session = _CODEX_SESSION
        else:
            path = transcript_paths(_AGY_SESSION, home=home)[0]
            path.parent.mkdir(parents=True)
            rows = [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\nquestion\n</USER_REQUEST>",
                    "created_at": "2026-12-12T12:00:00Z",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "content": f"MEIVA_DISPLAY_TO_USER\n{label} **preview**",
                    "created_at": "2026-12-12T12:00:01Z",
                },
            ]
            data = b""
            offsets: list[int] = []
            for row in rows:
                offsets.append(len(data))
                data += (json.dumps(row) + "\n").encode()
            _ = path.write_bytes(data)
            ledger = inputs_path(path)
            body = request_body(str(rows[0]["content"]))
            assert body is not None
            record_sent_input(
                ledger,
                key=key,
                min_offset=0,
                text_sha256=text_sha256(body),
                image_count=0,
            )
            record_bound_inputs(
                ledger, {offsets[0]: BoundInput(key, offsets[0], input_row_digest(rows[0]))}
            )
            session = _AGY_SESSION
        source = ExternalRecordSource(harness, home, workspace)
        sources = {harness: source}
        with writes.local_turn_transaction(_AGENT, write=True) as (conn, _):
            followed = store_scan(conn, source, session, now=_NOW)
            assert followed.written
            stored = read_projected_turn_for_inbox(conn, receipt.inbox_id)
            assert stored is not None
            _ = attach_projected_reply_publication(
                conn,
                stored,
                mode="prefix",
                created_at=_NOW,
                reply_text=f"MEIVA_DISPLAY_TO_USER\n{label} preview",
            )
        _ = sources
        projection = ProjectionReader(
            writes,
            now=_fixed_now,
        )
        (unread,) = (await _snapshot(writes, projection)).notifications
        assert unread.tag == unread_tag(_AGENT)
        assert unread.body == f"{label} preview"


class _ReplyModel(FakeMessagesListChatModel):
    def bind_tools(self, tools: object, **kwargs: object):
        del tools, kwargs
        return self

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        del run_manager, kwargs
        return self._generate(messages, stop, None)


def _model() -> _ReplyModel:
    response = AIMessageChunk(
        content="MEIVA_DISPLAY_TO_USER\nMeiva **preview**",
        response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
        additional_kwargs=reading_kwargs(UsageReading(1, 1)),
    )
    return _ReplyModel(responses=[response])


async def test_preview_resolves_a_meiva_harness_checkpoint_reply(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    spec = make_launch_spec(root)
    spec = spec.model_copy(update={"agent": _AGENT})
    (spec.host_home / "state" / "agents" / str(_AGENT)).mkdir(parents=True)
    writes = _writes(root)
    receipt = _receipt(writes, "meiva-input")
    frame = HarnessInput(
        receipt.inbox_operation_id,
        (),
        prompt=MeivaPrompt(
            inbox_id=receipt.inbox_id,
            text="question",
            source="user",
            created_at=_NOW,
            claimed_at=_NOW,
        ),
    )
    reader = asyncio.StreamReader()
    reader.feed_data(dump_command(frame))

    events: list[ArpEvent] = []

    async def write_event(event: ArpEvent) -> None:
        events.append(event)
        if isinstance(event, TurnCompleted):
            reader.feed_eof()

    def binder(_spec: object, _slices: object, _catalog: object) -> BaseChatModel:
        return _model()

    code = await run_harness(
        spec,
        executable=Path(sys.executable),
        clock=Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS),
        rng=seeded_rng(),
        reader=reader,
        write_event=write_event,
        bind_model=binder,
    )
    assert code == 0
    result = events[-1]
    assert isinstance(result, TurnCompleted) and result.committed is not None
    assert result.committed.status == "completed"
    observation = observe_meiva_turn(result.committed)
    with writes.local_turn_transaction(_AGENT, write=True) as (conn, _):
        _ = write_projection(
            conn,
            observation,
            TurnEvidencePlan((), has_reply=True, reply_mode="naive"),
            now=_NOW,
        )
    projection = ProjectionReader(writes, now=_fixed_now)
    assert await projection.read_latest_reply(_AGENT) == "Meiva **preview**"
    (unread,) = (await _snapshot(writes, projection)).notifications
    assert unread.body == "Meiva preview"


async def test_preview_resolves_autonomous_and_replacing_inline_replies(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    home = tmp_path / "provider-home"
    workspace = tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    source = ExternalRecordSource("claude_code", home, workspace)
    profile = RecordProfile("claude_code", provider_home=home, workspace=workspace)
    _ = source
    projection = ProjectionReader(
        writes,
        now=_fixed_now,
    )
    clock = clock_at(_NOW)
    path = project_record_path(home, workspace, _CLAUDE_SESSION)
    path.parent.mkdir(parents=True)

    def native_turn(prompt: str, reply: str) -> list[dict[str, object]]:
        return [
            {
                **_claude_row(
                    "user", f"{prompt}-user", None, "<task-notification>done</task-notification>"
                ),
                "promptId": prompt,
                "origin": {"kind": "task-notification"},
            },
            _claude_row(
                "assistant",
                f"{prompt}-reply",
                f"{prompt}-user",
                reply,
                message_id=f"msg-{prompt}",
            ),
        ]

    async def project(rows: list[dict[str, object]]) -> int:
        _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        scan = scan_external_record(source, _CLAUDE_SESSION, (), now=_NOW)
        assert not scan.gaps
        result = await record_observations(
            writes,
            clock,
            lambda _agent, _: profile,
            _AGENT,
            scan.turns,
            scan.gaps,
        )
        assert not result.gaps
        return len(result.turns)

    rows = native_turn("quiet", "")
    assert await project(rows) == 1
    assert await _snapshot(writes, projection) == NotificationSnapshot(
        unavailable_hosts=(), notifications=()
    )
    rows.extend(native_turn("public", "MEIVA_DISPLAY_TO_USER\nCLI **preview**"))
    assert await project(rows) == 1
    (unread,) = (await _snapshot(writes, projection)).notifications
    assert unread.body == "CLI preview"
    assert await project(rows) == 0
    assert (await _snapshot(writes, projection)).notifications == (unread,)

    with writes.local_turn_transaction(_AGENT, write=True) as (conn, _):
        _ = append_inline_publication(
            conn,
            "inline-1",
            "MEIVA_DISPLAY_TO_USER\nInline **preview**",
            created_at=_NOW,
        )
    (unread,) = (await _snapshot(writes, projection)).notifications
    assert unread.body == "Inline preview"


async def test_preview_reports_a_publication_when_its_record_is_missing(tmp_path: Path) -> None:
    root = tmp_path
    missing_writes = _writes(root)
    workspace = root / "work"
    workspace.mkdir()
    home = root / "provider-home"
    home.mkdir()
    receipt = _receipt(missing_writes, "missing-input")
    _claude_record(home, workspace, "Hidden **preview**", key=receipt.inbox_operation_id)
    source = ExternalRecordSource("claude_code", home, workspace)
    with missing_writes.local_turn_transaction(_AGENT, write=True) as (conn, _):
        followed = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
        assert followed.written
        stored = read_projected_turn_for_inbox(conn, receipt.inbox_id)
        assert stored is not None
        _ = attach_projected_reply_publication(
            conn,
            stored,
            mode="prefix",
            created_at=_NOW,
            reply_text=None,
        )
    record = project_record_path(home, workspace, _CLAUDE_SESSION)
    record.unlink()
    missing_projection = ProjectionReader(
        missing_writes,
        now=_fixed_now,
    )
    (unread,) = (await _snapshot(missing_writes, missing_projection)).notifications
    assert unread.body is None


async def _authorize() -> None:
    pass


async def _quote_reply(writes: HostLocalWrites, item_id: str) -> bool:
    return await valid_host_quote(
        writes,
        _USER,
        _AGENT,
        HostMessageQuote(source_item_id=item_id, text="selected text", role="assistant"),
    )


async def test_preview_is_droppable_and_only_the_record_changes_attention(tmp_path: Path) -> None:
    snapshots: list[tuple[TimelineItemV4, ...]] = []
    for path in ("connected", "lost_preview", "cold"):
        snapshots.append(await _preview_then_record(tmp_path / path, path))
    assert snapshots[0] == snapshots[1] == snapshots[2]


async def _preview_then_record(root: Path, scenario: str) -> tuple[TimelineItemV4, ...]:
    writes = _writes(root)
    key = _receipt(writes, "preview-test").inbox_operation_id
    stream = ConversationStreams(flush_interval_s=0)
    store = TimelineStoreV4()
    reader = ProjectionReader(writes, now=_fixed_now)
    home = root / "provider-home"
    profile = RecordProfile("claude_code", provider_home=home, workspace=root)
    source = ExternalRecordSource("claude_code", home, root)
    with writes.local_turn_transaction(_AGENT, write=False) as (conn, _):
        head = store.head_cursor(conn)[1]

    async def replay(after: int) -> ConversationReplay:
        with writes.local_turn_transaction(_AGENT, write=False) as (conn, _):
            return ConversationReplay(store.read_changes_since(conn, after), ())

    async with stream.subscribe(_AGENT, _authorize, after_rev=head, read_replay=replay) as frames:
        if scenario != "cold":
            await _observe_unrecorded_reply(
                writes, stream, frames, key, head, connected=scenario == "connected"
            )

        _claude_record(home, root, "recorded reply", key=key)
        scan = scan_external_record(
            source, _CLAUDE_SESSION, (key,), now=_NOW, writer_alive=scenario == "connected"
        )
        commit = await record_observations(
            writes, clock_at(_NOW), lambda _agent, _harness: profile, _AGENT, scan.turns, scan.gaps
        )
        assert len(commit.turns) == 1 and not commit.gaps
        stream.changed(_AGENT)
        if scenario == "connected":
            for kind in ("user_message", "assistant_message"):
                raw = await asyncio.wait_for(anext(frames), 1)
                assert raw.startswith(b"id: ")
                assert (
                    ItemUpsertFrame.model_validate_json(raw.split(b"data: ", 1)[1]).item.kind
                    == kind
                )
        assert await reader.read_latest_reply(_AGENT) == "recorded reply"
        [unread] = (await _snapshot(writes, reader)).notifications
        assert unread.body == "recorded reply"

    with writes.local_turn_transaction(_AGENT, write=False) as (conn, _):
        user, answer = store.read_page(conn, limit=10).items
        assert user.kind is TimelineItemKind.USER_MESSAGE
        assert user.turn_id == answer.turn_id and user.ended_at == answer.created_at
        assert latest_publication_seq(conn) == int(answer.seq)
    assert await _quote_reply(writes, answer.item_id)
    # The three test inbox deliveries happen at different wall-clock times.
    return user.model_copy(update={"created_at": None}), answer


async def _observe_unrecorded_reply(
    writes: HostLocalWrites,
    stream: ConversationStreams,
    frames: AsyncIterator[bytes],
    key: str,
    head: int,
    *,
    connected: bool,
) -> None:
    live = LiveTimeline(
        LaneRecords(writes, _fixed_now),
        _fixed_now,
        stream.publish_upsert,
        stream.publish_delta,
        stream.changed,
    )
    reader = ProjectionReader(writes, now=_fixed_now)
    turn_id = key_uuid(key)
    view = live.begin(
        _AGENT,
        TurnStarted(turn_id, TurnOrigin.INPUT, (key,), 1),
        "running",
        ProviderTurn(_CLAUDE_SESSION, turn_id),
        Harness.CLAUDE_CODE,
    )
    await live.observe(_AGENT, view, TextDelta(turn_id, "MEIVA_DIS", "reply"), (key,))
    await live.observe(_AGENT, view, TextDelta(turn_id, "PLAY_TO_USER\ntemporary", "reply"), (key,))
    raw = await asyncio.wait_for(anext(frames), 1)
    assert raw.startswith(b"event: item_upsert\n")
    draft = ItemUpsertFrame.model_validate_json(raw.split(b"data: ", 1)[1]).item
    raw = await asyncio.wait_for(anext(frames), 1)
    delta = ItemDeltaFrame.model_validate_json(raw.split(b"data: ", 1)[1])
    assert delta.delta == "temporary" and delta.item_id == draft.item_id
    await live.observe(_AGENT, view, TextBlockCompleted(turn_id, "reply", "reply"), (key,))
    await live.observe(_AGENT, view, ToolUse(turn_id, "call", "Bash", {"command": "ls"}), (key,))
    if connected:
        for kind in ("assistant_message", "tool_call", "tool_call_output"):
            raw = await asyncio.wait_for(anext(frames), 1)
            preview = ItemUpsertFrame.model_validate_json(raw.split(b"data: ", 1)[1])
            assert preview.item.kind == kind
    await _assert_record_has_no_preview(writes, reader, draft.item_id, head)
    if connected:
        await live.finish(_AGENT, view)
        raw = await asyncio.wait_for(anext(frames), 1)
        closed = ItemUpsertFrame.model_validate_json(raw.split(b"data: ", 1)[1])
        assert closed.item.turn_id == draft.turn_id
        assert closed.item.body_state is TimelineBodyState.UNAVAILABLE


async def _assert_record_has_no_preview(
    writes: HostLocalWrites, reader: ProjectionReader, item_id: str, head: int
) -> None:
    store = TimelineStoreV4()
    assert not await _quote_reply(writes, item_id)
    assert await reader.read_latest_reply(_AGENT) is None
    assert await reader.read_latest_output(_AGENT) is None
    assert not (await _snapshot(writes, reader)).notifications
    with writes.local_turn_transaction(_AGENT, write=False) as (conn, _):
        assert store.head_cursor(conn)[1] == head
        assert latest_publication_seq(conn) == 0
        assert not store.read_changes_since(conn, head).items


async def test_leftover_sqlite_preview_is_not_attention_or_quote_evidence(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    reader = ProjectionReader(writes, now=_fixed_now)
    with writes.local_turn_transaction(_AGENT, write=True) as (conn, _):
        _ = TimelineStoreV4().append_item(
            conn,
            TimelineItemWrite(
                item_id="old-preview",
                turn_id=UUID(int=1).hex,
                kind=TimelineItemKind.ASSISTANT_MESSAGE,
                status=TimelineItemStatus.COMPLETED,
                payload="MEIVA_DISPLAY_TO_USER\nuncommitted",
                meta=TimelineItemMeta(provider_turn_id="native-turn", reply_mode="prefix"),
            ),
        )
        assert latest_publication_seq(conn) == 0
    assert await reader.read_latest_reply(_AGENT) is None
    assert await reader.read_latest_output(_AGENT) is None
    assert not (await _snapshot(writes, reader)).notifications
    assert not await _quote_reply(writes, "old-preview")
