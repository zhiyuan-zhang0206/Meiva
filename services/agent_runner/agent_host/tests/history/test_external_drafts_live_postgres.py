from __future__ import annotations

from datetime import UTC, datetime
from json import dumps
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.messages.harness_input_key import row_input_key
from base.agents.messages.inbound import BROWSER_SEND_ID_KEY
from base.agents.messages.reply_intent import resolve_agent_reply
from base.agents.runtime_events.live_drafts import RuntimeDraftSnapshot, read_live_drafts
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.events.live.projection import TimelineDraft
from base.lm.harness import (
    AssistantText,
    ReasoningText,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.lm.harness import ReasoningDelta as HarnessReasoningDelta
from base.lm.harness.antigravity.transcript.input_store import text_sha256
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime_timeline import (
    external_timeline_origin,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    PreparedSource,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts

_STAMP = datetime(2026, 12, 3, 7, 0, tzinfo=UTC).isoformat()
_STAMP_MS = 1796281200000
_BUDGET = ReadBudget(max_bytes=128 * 1024, max_rows=256, max_prefix_bytes=128 * 1024)


async def _no_wakes(
    _conn: AsyncConnection, _source: PreparedSource, _facts: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    return ()


async def _setup_owner(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    *,
    harness: str,
    epoch_session_bound: bool = False,
) -> tuple[int, str, RuntimeIncarnation]:
    agent = create_agent(db_conn)
    machine = f"draft-live-{harness}"
    session_id = str(uuid4())
    context = uuid4()
    epoch_session = session_id if epoch_session_bound else None
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness) VALUES (%s,'idling',%s,%s)",
            (agent, machine, harness),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,session_id,source_start,switched_by) "
            "VALUES (%s,0,%s,%s,0,'birth')",
            (agent, harness, epoch_session),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
            "VALUES (%s,0,%s,true)",
            (agent, context),
        )
    _ = insert(db_conn, agent)
    owner = await admit_hosted_runtime(aops_pool, agent, machine, uuid4(), db=database)
    assert owner is not None
    return agent, session_id, owner


def _insert_claimed_inbound(
    db_conn: psycopg.Connection,
    agent_id: int,
    content: str,
    *,
    source: str = "user",
    browser_send_id: str | None = None,
) -> tuple[int, str]:
    payload = Jsonb({BROWSER_SEND_ID_KEY: browser_send_id}) if browser_send_id else None
    with db_conn.transaction():
        row = db_conn.execute(
            "INSERT INTO inbound_messages "
            "(agent_id, content, kind, source, status, created_at, claimed_at, payload) "
            "VALUES (%s, %s, 'chat', %s, 'claimed', %s, %s, %s) RETURNING id",
            (agent_id, content, source, _STAMP, _STAMP, payload),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    return row[0], row_input_key(row[0], None)


def _drafts_by_kind(
    drafts: list[TimelineDraft], kind: str, *, nonempty: bool = False
) -> list[TimelineDraft]:
    return [d for d in drafts if d.kind == kind and (not nonempty or bool(d.text))]


def _completed(turn_id: str, session_id: str) -> TurnCompleted:
    return TurnCompleted(
        turn_id=turn_id,
        session_id=session_id,
        text="done",
        subtype="success",
        is_error=False,
        interrupted=False,
        stop_reason="end_turn",
        num_turns=1,
        duration_ms=100,
        usage=Usage(),
        cost_usd=None,
        cumulative_cost_usd=None,
        permission_denials=(),
        generation=1,
    )


def _write_harness_turn_record(
    record_file: Path,
    *,
    harness: str,
    input_key: str,
    input_text: str,
    reply_text: str,
    provider_turn_id: str,
) -> str | None:
    if harness == "codex":
        block = "msg-codex-1"
        rows: list[dict[str, object]] = [
            {"type": "session_meta", "payload": {"history_mode": "paginated"}},
            {
                "timestamp": _STAMP,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": provider_turn_id,
                    "started_at_ms": _STAMP_MS,
                    "completed_at_ms": _STAMP_MS,
                    "item": {
                        "type": "UserMessage",
                        "id": "u-1",
                        "client_id": input_key,
                        "content": [{"type": "text", "text": input_text}],
                    },
                },
            },
            {
                "timestamp": _STAMP,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": provider_turn_id,
                    "started_at_ms": _STAMP_MS,
                    "completed_at_ms": _STAMP_MS,
                    "item": {
                        "type": "AgentMessage",
                        "id": block,
                        "content": [{"type": "Text", "text": reply_text}],
                    },
                },
            },
        ]
        _ = record_file.write_text("".join(dumps(row) + "\n" for row in rows), encoding="utf-8")
        return block
    if harness == "claude_code":
        message_id = "msg-claude-1"
        rows = [
            {"type": "last-prompt"},
            {
                "type": "user",
                "uuid": wire_id(harness, input_key),
                "timestamp": _STAMP,
                "promptId": provider_turn_id,
                "message": {"role": "user", "content": input_text},
            },
            {
                "type": "assistant",
                "uuid": "asst-claude-1",
                "timestamp": _STAMP,
                "apiBlockIndex": 0,
                "message": {
                    "id": message_id,
                    "role": "assistant",
                    "model": "claude",
                    "content": [{"type": "text", "text": reply_text}],
                },
            },
        ]
        _ = record_file.write_text("".join(dumps(row) + "\n" for row in rows), encoding="utf-8")
        return f"{message_id}:0"
    header = (
        dumps({"type": "PLANNER_RESPONSE", "status": "GENERATING", "created_at": _STAMP}) + "\n"
    )
    user_row = (
        dumps(
            {
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _STAMP,
                "content": (
                    f"<USER_REQUEST>\n<!-- meiva-input:{text_sha256(input_key)} -->\n"
                    f"{input_text}\n</USER_REQUEST>"
                ),
            }
        )
        + "\n"
    )
    reply_row = (
        dumps(
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _STAMP,
                "content": reply_text,
            }
        )
        + "\n"
    )
    _ = record_file.write_text(header + user_row + reply_row, encoding="utf-8")
    return f"agy:{len((header + user_row).encode('utf-8'))}"


async def _register_turn_record(
    aops_pool: AsyncConnectionPool,
    owner: RuntimeIncarnation,
    tmp_path: Path,
    *,
    agent: int,
    session_id: str,
    harness: str,
    input_key: str,
    input_text: str,
    reply_text: str,
    provider_turn: str,
) -> tuple[RecordStore, str | None]:
    record_file = tmp_path / f"{harness}-{session_id}.jsonl"
    reply_block = _write_harness_turn_record(
        record_file,
        harness=harness,
        input_key=input_key,
        input_text=input_text,
        reply_text=reply_text,
        provider_turn_id=provider_turn,
    )
    store = RecordStore(
        aops_pool, produce_timeline=RecordTimeline(UserDeliveryMode.NAIVE, UnreadRows())
    )
    binding = BindingSpec(uuid4(), agent, 0, session_id, harness, f"draft-live-{harness}", 0, 1)
    assert await store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(
                "record", session_id, record_file, "jsonl-v1", ZERO_CUT, ZERO_CUT, ZERO_CUT
            ),
        ),
        writer_closed=True,
    )
    return store, reply_block


async def _stream_full_turn(
    observer: ExternalDrafts,
    *,
    harness: str,
    session_id: str,
    reply_text: str,
    reply_block: str | None,
) -> None:
    if harness == "codex":
        await observer.observe(ReasoningText("live-1", "Codex thought"), session_id)
    else:
        block = "r-0" if harness == "claude_code" else None
        await observer.observe(
            HarnessReasoningDelta("live-1", f"{harness} thought", block), session_id
        )
    await observer.observe(
        ToolUse("live-1", "call-1", "command", {"command": "echo hi"}), session_id
    )
    await observer.observe(ToolResult("live-1", "call-1", False, "hi\n"), session_id)
    await observer.observe(TextDelta("live-1", reply_text, reply_block), session_id)
    await observer.observe(AssistantText("live-1", reply_text, block=reply_block), session_id)
    await observer.observe(_completed("live-1", session_id), session_id)


async def _assert_live_stream_and_snapshot(
    event_bus: EventBus,
    *,
    agent: int,
    inbound_id: int,
    reply_text: str,
    emitted: list[str],
) -> str:
    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    assert [d.inbound_id for d in _drafts_by_kind(drafts, "input")] == [inbound_id]
    assert len(_drafts_by_kind(drafts, "reasoning", nonempty=True)) == 1
    assert len(_drafts_by_kind(drafts, "tool_call")) == 1
    assert [d.done for d in _drafts_by_kind(drafts, "tool_result")] == [False, True]
    assert [d.text for d in _drafts_by_kind(drafts, "reply", nonempty=True)] == [reply_text]
    live_turn_id = drafts[0].turn_id

    snapshot = await read_live_drafts(event_bus, agent)
    assert snapshot is not None
    assert snapshot.turn_id == live_turn_id
    assert [b.kind for b in snapshot.blocks] == [
        "input",
        "reasoning",
        "tool_call",
        "tool_result",
        "reply",
    ]
    return live_turn_id


def _assert_sealed_events(
    db_conn: psycopg.Connection,
    *,
    agent: int,
    harness: str,
    session_id: str,
    live_turn_id: str,
    reply_block: str | None,
) -> None:
    events = db_conn.execute(
        "SELECT kind, turn_id::text, block_id::text FROM agent_runtime_events "
        "WHERE agent_id=%s ORDER BY seq",
        (agent,),
    ).fetchall()
    opened = [row[1] for row in events if row[0] == "turn_opened"]
    replies = [(row[1], row[2]) for row in events if row[0] == "reply"]
    ended = [row[1] for row in events if row[0] == "turn_ended"]
    assert opened == [live_turn_id]
    assert len(replies) == 1
    assert replies[0][0] == live_turn_id
    if reply_block is not None:
        origin = external_timeline_origin(0, harness, session_id)
        assert replies[0][1] == str(timeline_id(origin, reply_block))
    assert live_turn_id in ended


@pytest.mark.parametrize("harness", ["codex", "claude_code", "antigravity"])
async def test_external_drafts_null_epoch_session_id_all_harnesses_and_record_recovery_handoff(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    harness: str,
) -> None:
    agent, session_id, owner = await _setup_owner(
        db_conn, aops_pool, database, harness=harness, epoch_session_bound=False
    )
    assert owner.write_lease is not None
    assert owner.write_lease.session_id is None

    send_id = "web-send:12472d5b-4ba3-4f7c-bfea-9df9f203ff95"
    inbound_id, input_key = _insert_claimed_inbound(
        db_conn, agent, f"Hello {harness}", browser_send_id=send_id
    )
    provider_turn = f"prov-{harness}-1"
    reply_text = f"Confirmed {harness} reply"
    store, reply_block = await _register_turn_record(
        aops_pool,
        owner,
        tmp_path,
        agent=agent,
        session_id=session_id,
        harness=harness,
        input_key=input_key,
        input_text=f"Hello {harness}",
        reply_text=reply_text,
        provider_turn=provider_turn,
    )

    hint_snapshots: list[RuntimeDraftSnapshot | None] = []

    async def on_hint(aid: int, _head: int) -> None:
        hint_snapshots.append(await read_live_drafts(event_bus, aid))

    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        emitted.append,
        on_hint,
        bus=event_bus,
        clock=system_clock(),
    )
    await observer.observe(
        TurnStarted(
            "live-1",
            TurnOrigin.INPUT,
            (input_key,),
            1,
            provider_turn_id=provider_turn if harness == "codex" else None,
        ),
        session_id,
    )
    assert len(hint_snapshots) == 1
    first_snap = hint_snapshots[0]
    assert first_snap is not None
    assert [(b.kind, b.inbound_id, b.browser_send_id) for b in first_snap.blocks] == [
        ("input", inbound_id, send_id)
    ]
    first_drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    assert [draft.browser_send_id for draft in _drafts_by_kind(first_drafts, "input")] == [send_id]

    await _stream_full_turn(
        observer,
        harness=harness,
        session_id=session_id,
        reply_text=reply_text,
        reply_block=reply_block,
    )
    live_turn_id = await _assert_live_stream_and_snapshot(
        event_bus, agent=agent, inbound_id=inbound_id, reply_text=reply_text, emitted=emitted
    )

    recovery = RecordRecovery(store, budget=_BUDGET, scan_limit=10, check_interval_s=0.0)
    (prepared,) = await recovery.prepare(owner, f"draft-live-{harness}")
    assert await store.seal(owner, prepared, uuid4(), reduce=_no_wakes)
    await observer.finish(force=True)
    assert await read_live_drafts(event_bus, agent) is None
    _assert_sealed_events(
        db_conn,
        agent=agent,
        harness=harness,
        session_id=session_id,
        live_turn_id=live_turn_id,
        reply_block=reply_block,
    )


async def test_external_drafts_rejects_mismatched_non_null_epoch_session_id(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    agent, session_id, owner = await _setup_owner(
        db_conn, aops_pool, database, harness="codex", epoch_session_bound=True
    )
    assert owner.write_lease is not None and owner.write_lease.session_id == session_id
    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool, owner, UserDeliveryMode.NAIVE, emitted.append, None, clock=system_clock()
    )
    await observer.observe(
        TurnStarted("t-wrong", TurnOrigin.INPUT, (), 1, provider_turn_id="prov-wrong"),
        "some-other-session",
    )
    await observer.observe(TextDelta("t-wrong", "ignored", "m-1"), "some-other-session")
    assert emitted == []
    rows = db_conn.execute(
        "SELECT kind FROM agent_runtime_events WHERE agent_id=%s", (agent,)
    ).fetchall()
    assert rows == []


@pytest.mark.parametrize("harness", ["claude_code", "antigravity"])
async def test_external_drafts_matches_binding_generation_after_cli_resume(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
    harness: str,
) -> None:
    agent, session_id, owner = await _setup_owner(
        db_conn, aops_pool, database, harness=harness, epoch_session_bound=False
    )
    _, input_key = _insert_claimed_inbound(db_conn, agent, "After resume")
    store, _ = await _register_turn_record(
        aops_pool,
        owner,
        tmp_path,
        agent=agent,
        session_id=session_id,
        harness=harness,
        input_key=input_key,
        input_text="After resume",
        reply_text="Resumed reply",
        provider_turn="p-resumed",
    )

    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool, owner, UserDeliveryMode.NAIVE, emitted.append, None, clock=system_clock()
    )
    await observer.observe(
        TurnStarted("resumed-turn", TurnOrigin.INPUT, (input_key,), 2), session_id
    )
    await observer.observe(TextDelta("resumed-turn", "Resumed reply", None), session_id)

    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    live_turn_id = drafts[0].turn_id

    recovery = RecordRecovery(store, budget=_BUDGET, scan_limit=10, check_interval_s=0.0)
    (prepared,) = await recovery.prepare(owner, f"draft-live-{harness}")
    assert await store.seal(owner, prepared, uuid4(), reduce=_no_wakes)
    await observer.finish(force=True)

    opened = [
        row[0]
        for row in db_conn.execute(
            "SELECT turn_id::text FROM agent_runtime_events "
            "WHERE agent_id=%s AND kind='turn_opened' ORDER BY seq",
            (agent,),
        ).fetchall()
    ]
    assert opened == [live_turn_id]


async def test_external_drafts_multiturn_closes_previous_turn_and_resets_state(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent, session_id, owner = await _setup_owner(
        db_conn, aops_pool, database, harness="codex", epoch_session_bound=False
    )
    id_1, key_1 = _insert_claimed_inbound(db_conn, agent, "Turn one")
    id_2, key_2 = _insert_claimed_inbound(db_conn, agent, "Turn two")

    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        emitted.append,
        None,
        bus=event_bus,
        clock=system_clock(),
    )
    await observer.observe(
        TurnStarted("t1", TurnOrigin.INPUT, (key_1,), 1, provider_turn_id="p-1"), session_id
    )
    await observer.observe(ReasoningText("t1", "First thought"), session_id)
    await observer.observe(TextDelta("t1", "Reply 1", "m-1"), session_id)
    await observer.observe(AssistantText("t1", "Reply 1", block="m-1"), session_id)
    await observer.observe(_completed("t1", session_id), session_id)

    await observer.observe(
        TurnStarted("t2", TurnOrigin.INPUT, (key_2,), 1, provider_turn_id="p-2"), session_id
    )
    await observer.observe(TextDelta("t2", "Reply 2", "m-2"), session_id)
    await observer.observe(AssistantText("t2", "Reply 2", block="m-2"), session_id)

    snapshot = await read_live_drafts(event_bus, agent)
    assert snapshot is not None
    assert [(b.block_id, b.kind, b.text) for b in snapshot.blocks] == [
        (
            str(timeline_id(external_timeline_origin(0, "codex", session_id), f"input/{id_2}")),
            "input",
            "Turn two",
        ),
        (
            str(timeline_id(external_timeline_origin(0, "codex", session_id), "m-2")),
            "reply",
            "Reply 2",
        ),
    ]
    assert all(b.inbound_id != id_1 for b in snapshot.blocks)

    await observer.finish(force=True)
    assert await read_live_drafts(event_bus, agent) is None

    boundaries = db_conn.execute(
        "SELECT kind, turn_id FROM agent_runtime_events WHERE agent_id=%s ORDER BY seq",
        (agent,),
    ).fetchall()
    origin = external_timeline_origin(0, "codex", session_id)
    t1_uuid = timeline_id(origin, "p-1")
    t2_uuid = timeline_id(origin, "p-2")
    assert boundaries == [
        ("turn_opened", t1_uuid),
        ("turn_ended", t1_uuid),
        ("turn_opened", t2_uuid),
        ("turn_ended", t2_uuid),
    ]


async def test_external_drafts_codex_multiphase_and_claude_multiblock_dedup(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    _, codex_session, codex_owner = await _setup_owner(
        db_conn, aops_pool, database, harness="codex", epoch_session_bound=False
    )
    codex_emitted: list[str] = []
    codex = ExternalDrafts(
        aops_pool,
        codex_owner,
        UserDeliveryMode.NAIVE,
        codex_emitted.append,
        None,
        clock=system_clock(),
    )
    await codex.observe(
        TurnStarted("c1", TurnOrigin.INPUT, (), 1, provider_turn_id="p-mp"), codex_session
    )
    await codex.observe(TextDelta("c1", "Checking output.", "msg-commentary"), codex_session)
    await codex.observe(
        AssistantText("c1", "Checking output.", block="msg-commentary"), codex_session
    )
    await codex.observe(ToolUse("c1", "exec-1", "command", {"command": "echo ok"}), codex_session)
    await codex.observe(ToolResult("c1", "exec-1", False, "ok\n"), codex_session)
    await codex.observe(TextDelta("c1", "It printed ok.", "msg-final"), codex_session)
    await codex.observe(AssistantText("c1", "It printed ok.", block="msg-final"), codex_session)

    codex_drafts = [TimelineDraft.model_validate_json(raw) for raw in codex_emitted]
    codex_replies = _drafts_by_kind(codex_drafts, "reply", nonempty=True)
    assert [d.text for d in codex_replies] == ["Checking output.", "It printed ok."]
    assert codex_replies[0].block_id != codex_replies[1].block_id
    assert len(_drafts_by_kind(codex_drafts, "tool_call")) == 1
    assert [d.text for d in _drafts_by_kind(codex_drafts, "tool_result")] == ["", "ok\n"]

    _, claude_session, claude_owner = await _setup_owner(
        db_conn, aops_pool, database, harness="claude_code", epoch_session_bound=False
    )
    claude_emitted: list[str] = []
    claude = ExternalDrafts(
        aops_pool,
        claude_owner,
        UserDeliveryMode.NAIVE,
        claude_emitted.append,
        None,
        clock=system_clock(),
    )
    await claude.observe(TurnStarted("cl-mb", TurnOrigin.INPUT, (), 1), claude_session)
    await claude.observe(TextDelta("cl-mb", "First block", "m1:0"), claude_session)
    await claude.observe(TextDelta("cl-mb", "Second block", "m1:1"), claude_session)
    await claude.observe(AssistantText("cl-mb", "First block", block="m1:0"), claude_session)
    await claude.observe(AssistantText("cl-mb", "Second block", block="m1:1"), claude_session)

    claude_drafts = [TimelineDraft.model_validate_json(raw) for raw in claude_emitted]
    claude_replies = _drafts_by_kind(claude_drafts, "reply", nonempty=True)
    assert [d.text for d in claude_replies] == ["First block", "Second block"]
    assert all(
        d.block_id is not None and not d.block_id.startswith("live_") for d in claude_replies
    )


async def test_antigravity_unkeyed_streaming_keeps_single_thinking_and_visible_reply_draft(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    agent, session_id, owner = await _setup_owner(
        db_conn, aops_pool, database, harness="antigravity", epoch_session_bound=False
    )
    _, opening_key = _insert_claimed_inbound(db_conn, agent, "Explain fix")
    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.PREFIX,
        emitted.append,
        None,
        bus=event_bus,
        clock=system_clock(),
    )

    _ = await observer.observe(
        TurnStarted("t-agy", TurnOrigin.INPUT, (opening_key,), 1), session_id
    )
    _ = await observer.observe(
        HarnessReasoningDelta("t-agy", "Thinking part 1. ", None), session_id
    )
    _ = await observer.observe(HarnessReasoningDelta("t-agy", "Thinking part 2.", None), session_id)
    _ = await observer.observe(
        ReasoningText("t-agy", "Thinking part 1. Thinking part 2.", None), session_id
    )
    _ = await observer.observe(
        ToolUse("t-agy", "tc-1", "read_file", {"Path": str(tmp_path / "x")}), session_id
    )
    _ = await observer.observe(ToolResult("t-agy", "tc-1", False, "ok"), session_id)
    _ = await observer.observe(TextDelta("t-agy", "MEIVA_DISPLAY_TO_USER\n", None), session_id)
    _ = await observer.observe(TextDelta("t-agy", "First chunk. ", None), session_id)
    _ = await observer.observe(TextDelta("t-agy", "Second chunk.", None), session_id)
    full_reply = "MEIVA_DISPLAY_TO_USER\nFirst chunk. Second chunk."
    _ = await observer.observe(
        AssistantText("t-agy", full_reply, block=None, generation=1), session_id
    )

    assert observer._tracker is not None
    snapshot = observer._tracker.snapshot()
    reasoning_blocks = [b for b in snapshot.blocks if b.kind == "reasoning"]
    reply_blocks = [b for b in snapshot.blocks if b.kind == "reply"]
    assert len(reasoning_blocks) == 1
    assert reasoning_blocks[0].text == "Thinking part 1. Thinking part 2."
    assert reasoning_blocks[0].done is True
    assert len(reply_blocks) == 1
    assert reply_blocks[0].text == full_reply
    assert reply_blocks[0].done is True
    body, visible = resolve_agent_reply(
        reply_blocks[0].text, non_human_wake=False, delivery_mode=UserDeliveryMode.PREFIX.value
    )
    assert visible is True
    assert body == "First chunk. Second chunk."

    _ = await observer.observe(
        TurnCompleted(
            turn_id="t-agy",
            session_id=session_id,
            text=full_reply,
            subtype="success",
            is_error=False,
            interrupted=False,
            stop_reason="end_turn",
            num_turns=1,
            duration_ms=1000,
            usage=Usage(10, 5),
            cost_usd=None,
            cumulative_cost_usd=None,
            permission_denials=(),
            generation=1,
        ),
        session_id,
    )
    await observer.finish(force=True)
