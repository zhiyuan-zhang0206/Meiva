from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Buffer
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatResult

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.agents.to_user.delivery.sqlite_store import append_inline_publication
from base.api_contracts.notification import NotificationSnapshot, unread_tag
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.fakes import clock_at
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.authority.peer_contract.tests.ids import CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.lm.catalog.provider_keys import ProviderKeys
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
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    follow_external_record,
    scan_external_record,
)
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
    record_evidence_factory,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.notifications.snapshot import (
    HostNotifications,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.startup import (
    record_observations,
)
from services.agent_runner.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    write_projection,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    attach_projected_reply_publication,
    read_projected_turn_for_inbox,
)
from services.meiva_harness.model import BoundModel
from services.meiva_harness.process import run_harness
from services.meiva_harness.protocol import (
    InputFrame,
    ResultFrame,
    dump_frame,
    input_uuid,
    parse_harness_frame,
)
from services.meiva_harness.tests.spec_fixture import make_launch_spec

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
    record_local(writes.node.host_db, writes.node.local_node, agent)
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
        InboundRequest(agent, _USER, OperationKey(key), "chat", "question")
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
        "timestamp": "2026-01-01T00:00:00Z",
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
            followed = follow_external_record(conn, source, session, now=_NOW)
            assert followed.written
            stored = read_projected_turn_for_inbox(conn, receipt.inbox_id)
            assert stored is not None
            _ = attach_projected_reply_publication(
                conn,
                stored,
                mode="prefix",
                created_at=_NOW,
            )
        projection = ProjectionReader(
            writes,
            evidence=record_evidence_factory(lambda _agent, name, table=sources: table.get(name)),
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
        usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    )
    return _ReplyModel(responses=[response])


async def test_preview_resolves_a_meiva_harness_checkpoint_reply(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    spec = make_launch_spec(root)
    spec = spec.model_copy(update={"agent": _AGENT, "database": root / "meiva_harness.db"})
    writes = _writes(root)
    receipt = _receipt(writes, "meiva-input")
    frame = InputFrame(
        input_key=receipt.inbox_operation_id,
        input_uuid=input_uuid(receipt.inbox_operation_id),
        inbox_id=receipt.inbox_id,
        text="question",
        source="user",
        created_at=_NOW,
        claimed_at=_NOW,
    )
    reader = asyncio.StreamReader()
    reader.feed_data(dump_frame(frame))

    class _SessionOutput(io.BytesIO):
        def write(self, data: Buffer, /) -> int:
            if isinstance(parse_harness_frame(bytes(memoryview(data))), ResultFrame):
                reader.feed_eof()
            return super().write(data)

    output = _SessionOutput()

    def binder(_spec: object, _slices: object, _catalog: object) -> BoundModel:
        return BoundModel(_model(), ProviderKeys({}))

    code = await run_harness(
        spec,
        clock=Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS),
        rng=seeded_rng(),
        reader=reader,
        output=output,
        bind_model=binder,
    )
    assert code == 0
    parsed = [parse_harness_frame(line) for line in output.getvalue().splitlines()]
    assert isinstance(parsed[-1], ResultFrame) and parsed[-1].status == "completed"
    result = parsed[-1]
    identity = ProjectedTurnResult(
        harness="meiva",
        session_id=str(spec.thread_id),
        provider_turn_id=str(result.turn),
        checkpoint_id=result.checkpoint_id,
    )
    observation = TurnObservation(
        identity, ProjectedTurnStatus.COMPLETED, (receipt.inbox_operation_id,)
    )
    with writes.local_turn_transaction(_AGENT, write=True) as (conn, _):
        _ = write_projection(
            conn,
            observation,
            profile=RecordProfile("meiva", meiva_database=spec.database),
            now=_NOW,
            has_reply=True,
            reply_mode="naive",
        )
    projection = ProjectionReader(
        writes, meiva_database=lambda _agent: spec.database, now=_fixed_now
    )
    assert (
        await projection.read_latest_reply(_AGENT, authorize=lambda _state: None)
        == "Meiva **preview**"
    )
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
    projection = ProjectionReader(
        writes,
        evidence=record_evidence_factory(lambda _agent, _harness: source),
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

    def project(rows: list[dict[str, object]]) -> int:
        _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        scan = scan_external_record(source, _CLAUDE_SESSION, (), now=_NOW)
        assert not scan.gaps
        result = record_observations(
            writes,
            clock,
            lambda _agent, _: profile,
            None,
            _AGENT,
            scan.turns,
            scan.gaps,
        )
        assert not result.gaps
        return len(result.turns)

    rows = native_turn("quiet", "")
    assert project(rows) == 1
    assert await _snapshot(writes, projection) == NotificationSnapshot(
        unavailable_hosts=(), notifications=()
    )
    rows.extend(native_turn("public", "MEIVA_DISPLAY_TO_USER\nCLI **preview**"))
    assert project(rows) == 1
    (unread,) = (await _snapshot(writes, projection)).notifications
    assert unread.body == "CLI preview"
    assert project(rows) == 0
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
        followed = follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW)
        assert followed.written
        stored = read_projected_turn_for_inbox(conn, receipt.inbox_id)
        assert stored is not None
        _ = attach_projected_reply_publication(
            conn,
            stored,
            mode="prefix",
            created_at=_NOW,
        )
    record = project_record_path(home, workspace, _CLAUDE_SESSION)
    record.unlink()
    missing_projection = ProjectionReader(
        missing_writes,
        evidence=record_evidence_factory(lambda _agent, name: {"claude_code": source}.get(name)),
        now=_fixed_now,
    )
    (unread,) = (await _snapshot(missing_writes, missing_projection)).notifications
    assert unread.body is None
