from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.history.runtime_locators import source_key
from base.agents.messages.harness_input_key import row_input_key
from base.agents.runtime_events.live_drafts import (
    LIVE_DRAFTS_TTL_S,
    MAX_SNAPSHOT_BLOCKS,
    MAX_SNAPSHOT_TOTAL_CHARS,
    RuntimeDraftSnapshot,
    bound_snapshot,
    clear_live_drafts,
    read_live_drafts,
)
from base.agents.runtime_events.model import IndexedEvent
from base.api_contracts.runtime_event import ActiveDraftBlock, RuntimeEventV2, format_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.fakes import clock_over, system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.events.live.projection import (
    EVENT_ADAPTER,
    ChatDelta,
    ChatStart,
    CodeDelta,
    CodeStart,
    CompactFinished,
    CompactStarted,
    ExecOutput,
    ExecOutputChunk,
    ExecStart,
    ReasoningDelta,
    ReasoningStart,
    TimelineDraft,
)
from base.lm.harness import (
    AssistantText,
    ContextCompacted,
    InputInContext,
    ReasoningText,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.lm.harness import ReasoningDelta as HarnessReasoningDelta
from base.native_process.runtime_incarnation import RuntimeIncarnation, RuntimeWriteLease
from base.native_process.turn_identity import HostedTurnResources, NativeTurn
from services.agent_runner.agent_host.runtime_timeline import TimelineScope, timeline_id
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts, NativeDrafts
from services.agent_runner.agent_host.timeline.live_tracker import LiveBlockTracker


@pytest.mark.parametrize("model", [ActiveDraftBlock, TimelineDraft, RuntimeEventV2, IndexedEvent])
def test_runtime_timing_models_reject_inverted_timestamps(
    model: type[ActiveDraftBlock | TimelineDraft | RuntimeEventV2 | IndexedEvent],
) -> None:
    at = datetime(2026, 12, 4, 5, 0, 0, 125000, tzinfo=UTC)
    end = at - timedelta(milliseconds=125)
    context_id, turn_id = uuid4(), uuid4()
    fields: dict[str, object] = {
        "kind": "reply",
        "turn_id": str(turn_id),
        "started_at": format_utc_ms(at),
        "ended_at": format_utc_ms(end),
    }
    if model is TimelineDraft or model is ActiveDraftBlock:
        fields.update(block_id="block", delta_seq="1", text="Reply", done=True)
        if model is TimelineDraft:
            fields.update(agent_id=1, epoch=0, context_id=str(context_id), op="replace")
    else:
        fields.update(
            epoch=0,
            context_id=str(context_id),
            provenance="host",
            source_key=source_key(1, "test", "event", "reply"),
        )
        if model is RuntimeEventV2:
            fields.update(
                agent_id=1, seq="1", schema_version=2, block_id=None, body_state="offline"
            )
        else:
            fields.update(
                semantic_digest="b" * 64,
                visible=True,
                quote_eligible=False,
            )
    with pytest.raises(ValidationError, match="ended_at must not precede started_at"):
        _ = model.model_validate(fields)
    fields["ended_at"] = format_utc_ms(at)
    _ = model.model_validate(fields)
    del fields["started_at"]
    with pytest.raises(ValidationError, match="started_at"):
        _ = model.model_validate(fields)


async def _noop_stop(_verb: Literal["restart"] | None) -> None:
    return None


async def test_throttled_snapshot_flushes_the_last_delta_without_more_frames(
    db_conn: psycopg.Connection, event_bus: EventBus
) -> None:
    agent = create_agent(db_conn)
    timers = ManualTimers()
    clock = clock_over(timers)
    tracker = LiveBlockTracker(
        agent_id=agent, epoch=0, context_id="context", turn_id="turn", turn_started_at=clock.now()
    )
    payloads: list[str] = []
    try:
        assert tracker.emit(
            "block", "reasoning", "initial", replace=False, now=clock.now(), enqueue=payloads.append
        )
        await tracker.sync_snapshot(event_bus, force=True, clock=clock)
        assert tracker.emit(
            "block", "reasoning", " tail", replace=False, now=clock.now(), enqueue=payloads.append
        )
        await tracker.sync_snapshot(event_bus, force=False, clock=clock)
        async with asyncio.timeout(2):
            while True:
                snapshot = await read_live_drafts(event_bus, agent)
                if snapshot is not None and snapshot.blocks[0].delta_seq == "2":
                    assert snapshot.blocks[0].text == "initial tail"
                    break
        assert timers.sleeps == [0.5]
    finally:
        await tracker.stop_snapshots()
        _ = await clear_live_drafts(event_bus, agent)


def _native_writer() -> tuple[NativeDrafts, int, str]:
    agent = 42
    lease = RuntimeWriteLease(
        id=uuid4(),
        machine="unit-machine",
        harness="meiva",
        epoch=0,
        session_id=None,
        activation_version=1,
    )
    scope = TimelineScope(
        epoch=0, context_id=uuid4(), mode=UserDeliveryMode.NAIVE.value, reference_ready=True
    )
    t0 = datetime(2026, 12, 4, 5, 0, tzinfo=UTC)
    resources = HostedTurnResources(
        native_turn=NativeTurn(agent, lease.id, 1, _noop_stop, started_at=t0)
    )
    clock = Clock(ClockConfig("UTC", None, False), timers=SYSTEM_TIMERS, now=lambda: t0)
    return (
        NativeDrafts(scope, lease, resources, clock=clock),
        agent,
        str(timeline_id(str(lease.id), "1")),
    )


async def _setup_external_owner(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
    *,
    harness: str,
    sealed: bool = False,
) -> tuple[int, str, RuntimeIncarnation]:
    agent = create_agent(db_conn)
    machine = f"draft-ext-{harness}"
    session_id = str(uuid4())
    context = uuid4()
    record_file = tmp_path / f"{harness}-{session_id}.jsonl"
    _ = record_file.write_text('{"type":"USER_INPUT","status":"DONE"}\n', encoding="utf-8")
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness) VALUES (%s,'idling',%s,%s)",
            (agent, machine, harness),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,session_id,source_start,switched_by) "
            "VALUES (%s,0,%s,%s,0,'birth')",
            (agent, harness, session_id),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
            "VALUES (%s,0,%s,true)",
            (agent, context),
        )
    _ = insert(db_conn, agent)
    owner = await admit_hosted_runtime(aops_pool, agent, machine, uuid4(), db=database)
    assert owner is not None
    if sealed:
        binding_id = uuid4()
        store = RecordStore(aops_pool)
        binding = BindingSpec(binding_id, agent, 0, session_id, harness, machine, 0, 1)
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
        with db_conn.transaction():
            _ = db_conn.execute(
                "UPDATE runtime_source_watermarks SET seal_id=%s WHERE binding_id=%s",
                (uuid4(), binding_id),
            )
    return agent, session_id, owner


def _insert_claimed_inbound(
    db_conn: psycopg.Connection,
    agent_id: int,
    content: str,
    *,
    source: str = "user",
) -> tuple[int, str]:
    with db_conn.transaction():
        row = db_conn.execute(
            """
            INSERT INTO inbound_messages (agent_id, content, kind, source, status, claimed_at)
            VALUES (%s, %s, 'chat', %s, 'claimed', statement_timestamp())
            RETURNING id
            """,
            (agent_id, content, source),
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


def test_native_drafts_emit_reasoning_code_exec_completion_and_reply_kinds() -> None:
    writer, agent, turn = _native_writer()
    emitted: list[str] = []

    writer(ReasoningStart(agent_id=agent, item_id="1.0").model_dump_json(), emitted.append)
    writer(
        ReasoningDelta(agent_id=agent, item_id="1.0", content="plan").model_dump_json(),
        emitted.append,
    )
    writer(CodeStart(agent_id=agent, item_id="1.1").model_dump_json(), emitted.append)
    writer(
        CodeDelta(agent_id=agent, item_id="1.1", content="x = 1").model_dump_json(), emitted.append
    )
    writer(ExecStart(agent_id=agent, item_id="2.0").model_dump_json(), emitted.append)
    writer(
        ExecOutputChunk(
            agent_id=agent, item_id="2.0", content="", keepalive=True
        ).model_dump_json(),
        emitted.append,
    )
    writer(
        ExecOutputChunk(agent_id=agent, item_id="2.0", content="ok\n").model_dump_json(),
        emitted.append,
    )
    writer(
        ExecOutput(agent_id=agent, item_id="2.0", content="final ok\n").model_dump_json(),
        emitted.append,
    )
    writer(ChatStart(agent_id=agent, item_id="3.0").model_dump_json(), emitted.append)
    writer(
        ChatDelta(agent_id=agent, item_id="3.0", content="done").model_dump_json(), emitted.append
    )

    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    assert [(d.kind, d.delta_seq, d.op, d.text, d.done, d.turn_id) for d in drafts] == [
        ("reasoning", "1", "append", "", None, turn),
        ("reasoning", "2", "append", "plan", None, turn),
        ("reasoning", "3", "append", "", True, turn),
        ("tool_call", "1", "append", "", None, turn),
        ("tool_call", "2", "append", "x = 1", None, turn),
        ("tool_call", "3", "append", "", True, turn),
        ("tool_result", "1", "append", "", None, turn),
        ("tool_result", "2", "append", "ok\n", None, turn),
        ("tool_result", "3", "replace", "final ok\n", True, turn),
        ("reply", "1", "append", "done", None, turn),
    ]
    assert drafts[0].block_id == str(timeline_id(turn, "0/1.0"))
    assert drafts[3].block_id == str(timeline_id(turn, "0/1.1"))
    assert drafts[6].block_id == str(timeline_id(turn, "0/2.0"))
    assert drafts[9].block_id == str(timeline_id(turn, "0/3.0"))
    assert all(d.started_at for d in drafts)
    assert all(d.ended_at is not None for d in drafts if d.done is True)
    assert all(d.ended_at is None for d in drafts if not d.done)


def test_native_drafts_keepalive_bootstraps_unseen_exec_without_spam() -> None:
    writer, agent, _ = _native_writer()
    emitted: list[str] = []

    writer(
        ExecOutputChunk(
            agent_id=agent, item_id="4.0", content="", keepalive=True
        ).model_dump_json(),
        emitted.append,
    )
    writer(
        ExecOutputChunk(
            agent_id=agent, item_id="4.0", content="", keepalive=True
        ).model_dump_json(),
        emitted.append,
    )
    writer(
        ExecOutputChunk(agent_id=agent, item_id="4.0", content="line1\n").model_dump_json(),
        emitted.append,
    )

    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    assert [(d.kind, d.delta_seq, d.text) for d in drafts] == [
        ("tool_result", "1", ""),
        ("tool_result", "2", "line1\n"),
    ]


def test_bound_snapshot_caps_block_count_and_text_size() -> None:
    blocks = tuple(
        ActiveDraftBlock(
            turn_id="turn-1",
            block_id=f"live_{idx}",
            kind="reasoning",
            delta_seq="1",
            text="x" * 2048,
            done=True,
            started_at="2026-12-04T05:00:00.000Z",
            ended_at="2026-12-04T05:00:01.000Z",
        )
        for idx in range(MAX_SNAPSHOT_BLOCKS + 20)
    )
    snapshot = bound_snapshot(
        RuntimeDraftSnapshot(epoch=0, context_id="ctx-1", turn_id="turn-1", blocks=blocks)
    )
    assert len(snapshot.blocks) <= MAX_SNAPSHOT_BLOCKS
    assert sum(len(block.text) for block in snapshot.blocks) <= 256 * 1024


def _assert_antigravity_multistep_drafts(
    drafts: list[TimelineDraft], inbound_1: int, inbound_2: int
) -> None:
    inputs = _drafts_by_kind(drafts, "input")
    assert [(d.inbound_id, d.source, d.text, d.done) for d in inputs] == [
        (inbound_1, "user", "First message", True),
        (inbound_2, "agent:405", "Coalesced note", True),
    ]
    reasonings = _drafts_by_kind(drafts, "reasoning", nonempty=True)
    assert [d.text for d in reasonings] == ["step 1 think", "step 2 think"]
    assert reasonings[0].block_id != reasonings[1].block_id
    tool_calls = _drafts_by_kind(drafts, "tool_call")
    assert [(d.source, d.text, d.done) for d in tool_calls] == [("run_command", "ls -la", True)]
    tool_results = _drafts_by_kind(drafts, "tool_result")
    assert [(d.op, d.text, d.done, d.is_error) for d in tool_results] == [
        ("append", "", False, None),
        ("replace", "README.md\n", True, False),
    ]
    assert tool_calls[0].block_id == tool_results[0].block_id == tool_results[1].block_id
    assert [d.text for d in _drafts_by_kind(drafts, "reply", nonempty=True)] == ["Final ", "answer"]


async def test_external_drafts_antigravity_unsealed_coalesced_multistep_and_snapshot(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    agent, session_id, owner = await _setup_external_owner(
        db_conn, aops_pool, database, tmp_path, harness="antigravity", sealed=False
    )
    inbound_1, key_1 = _insert_claimed_inbound(db_conn, agent, "First message", source="user")
    inbound_2, key_2 = _insert_claimed_inbound(db_conn, agent, "Coalesced note", source="agent:405")
    clock = Clock(
        ClockConfig("UTC", None, False),
        timers=SYSTEM_TIMERS,
        now=lambda: datetime(2026, 12, 3, 1, 0, tzinfo=UTC),
    )

    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        emitted.append,
        None,
        bus=event_bus,
        clock=clock,
    )
    await observer.observe(TurnStarted("bridge-1", TurnOrigin.INPUT, (key_1, key_2), 1), session_id)
    await observer.observe(HarnessReasoningDelta("bridge-1", "step 1 think", None), session_id)
    await observer.observe(
        ToolUse("bridge-1", "tc-1", "run_command", {"CommandLine": "ls -la"}), session_id
    )
    await observer.observe(ToolResult("bridge-1", "tc-1", False, "README.md\n"), session_id)
    await observer.observe(HarnessReasoningDelta("bridge-1", "step 2 think", None), session_id)
    await observer.observe(TextDelta("bridge-1", "Final ", None), session_id)
    await observer.observe(TextDelta("bridge-1", "answer", None), session_id)
    await observer.observe(AssistantText("bridge-1", "Final answer"), session_id)
    await observer.observe(_completed("bridge-1", session_id), session_id)

    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    _assert_antigravity_multistep_drafts(drafts, inbound_1, inbound_2)

    snapshot = await read_live_drafts(event_bus, agent)
    assert snapshot is not None
    assert [b.kind for b in snapshot.blocks] == [
        "input",
        "input",
        "reasoning",
        "tool_call",
        "tool_result",
        "reasoning",
        "reply",
    ]
    assert snapshot.blocks[4].done is True
    assert snapshot.blocks[4].text == "README.md\n"
    assert snapshot.blocks[6].text == "Final answer"

    await observer.finish(force=True)
    assert await read_live_drafts(event_bus, agent) is None


async def test_external_drafts_codex_reasoning_text_tools_and_compaction(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    _, session_id, owner = await _setup_external_owner(
        db_conn, aops_pool, database, tmp_path, harness="codex", sealed=True
    )
    clock = Clock(
        ClockConfig("UTC", None, False),
        timers=SYSTEM_TIMERS,
        now=lambda: datetime(2026, 12, 3, 1, 5, tzinfo=UTC),
    )
    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool, owner, UserDeliveryMode.NAIVE, emitted.append, None, clock=clock
    )
    await observer.observe(
        TurnStarted("codex-1", TurnOrigin.INPUT, (), 1, provider_turn_id="prov-turn-9"),
        session_id,
    )
    await observer.observe(ReasoningText("codex-1", "Codex summary reasoning"), session_id)
    await observer.observe(
        ToolUse("codex-1", "cmd-1", "command", {"command": "pytest -q"}), session_id
    )
    await observer.observe(ToolResult("codex-1", "cmd-1", False, "1 passed"), session_id)
    await observer.observe(TextDelta("codex-1", "All green", "msg-9"), session_id)
    await observer.observe(AssistantText("codex-1", "All green", block="msg-9"), session_id)
    await observer.observe(ContextCompacted(turn_id="codex-1"), session_id)

    parsed = [EVENT_ADAPTER.validate_json(raw) for raw in emitted]
    drafts = [event for event in parsed if isinstance(event, TimelineDraft)]
    assert [(d.kind, d.op, d.text, d.done, d.source) for d in drafts] == [
        ("reasoning", "replace", "Codex summary reasoning", True, None),
        ("tool_call", "replace", "pytest -q", True, "command"),
        ("tool_result", "append", "", False, None),
        ("tool_result", "replace", "1 passed", True, None),
        ("reply", "append", "All green", None, None),
        ("reply", "append", "", True, None),
    ]
    compacts = [event for event in parsed if isinstance(event, (CompactStarted, CompactFinished))]
    assert len(compacts) == 2
    assert isinstance(compacts[0], CompactStarted)
    assert isinstance(compacts[1], CompactFinished)
    assert compacts[0].compact_id == compacts[1].compact_id
    assert compacts[0].compact_id.startswith("external:")


async def test_external_drafts_claude_keyed_dedup_chunking_and_steered_input(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    agent, session_id, owner = await _setup_external_owner(
        db_conn, aops_pool, database, tmp_path, harness="claude_code", sealed=True
    )
    steered_id, steered_key = _insert_claimed_inbound(db_conn, agent, "Steered follow-up")
    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool, owner, UserDeliveryMode.NAIVE, emitted.append, None, clock=system_clock()
    )
    await observer.observe(TurnStarted("cl-1", TurnOrigin.INPUT, (), 1), session_id)
    await observer.observe(HarnessReasoningDelta("cl-1", "keyed think", "m1:0"), session_id)
    await observer.observe(ReasoningText("cl-1", "keyed think", block="m1:0"), session_id)
    await observer.observe(
        ToolUse("cl-1", "tu-big", "Bash", {"command": "cat big.log"}), session_id
    )
    big_output = "A" * 20000
    await observer.observe(ToolResult("cl-1", "tu-big", True, big_output), session_id)
    await observer.observe(InputInContext(steered_key, "cl-1", 1), session_id)
    await observer.observe(TextDelta("cl-1", "Done", "m2:0"), session_id)
    await observer.observe(AssistantText("cl-1", "Done", block="m2:0"), session_id)

    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    assert [d.text for d in _drafts_by_kind(drafts, "reasoning", nonempty=True)] == ["keyed think"]

    result_frames = _drafts_by_kind(drafts, "tool_result")
    assert [(d.op, len(d.text), d.done, d.is_error) for d in result_frames] == [
        ("append", 0, False, None),
        ("replace", 16384, None, None),
        ("append", 3616, True, True),
    ]

    steered_inputs = _drafts_by_kind(drafts, "input")
    assert [(d.inbound_id, d.text, d.done) for d in steered_inputs] == [
        (steered_id, "Steered follow-up", True)
    ]
    assert [d.text for d in _drafts_by_kind(drafts, "reply", nonempty=True)] == ["Done"]


def test_bound_snapshot_preserves_inputs_replies_and_newest_blocks_under_budget() -> None:
    assert LIVE_DRAFTS_TTL_S >= 3600
    blocks = [
        ActiveDraftBlock(
            turn_id="turn-1",
            block_id="live_input_1",
            kind="input",
            delta_seq="1",
            text="Opening question",
            done=True,
            started_at="2026-12-04T05:00:00.000Z",
            ended_at="2026-12-04T05:00:00.000Z",
            source="user",
            inbound_id=1,
        )
    ]
    for idx in range(40):
        blocks.append(
            ActiveDraftBlock(
                turn_id="turn-1",
                block_id=f"tool-{idx}",
                kind="tool_result",
                delta_seq="1",
                text=f"out-{idx}:" + ("x" * 16000),
                done=True,
                started_at="2026-12-04T05:00:00.000Z",
                ended_at="2026-12-04T05:00:01.000Z",
            )
        )
    blocks.extend(
        [
            ActiveDraftBlock(
                turn_id="turn-1",
                block_id="live_input_2",
                kind="input",
                delta_seq="1",
                text="Steered question",
                done=True,
                started_at="2026-12-04T05:00:01.000Z",
                ended_at="2026-12-04T05:00:01.000Z",
                source="user",
                inbound_id=2,
            ),
            ActiveDraftBlock(
                turn_id="turn-1",
                block_id="live_reply_final",
                kind="reply",
                delta_seq="1",
                text="MEIVA_DISPLAY_TO_USER\nCurrent progress looks good.",
                done=True,
                started_at="2026-12-04T05:00:01.000Z",
                ended_at="2026-12-04T05:00:02.000Z",
            ),
        ]
    )

    snapshot = bound_snapshot(
        RuntimeDraftSnapshot(epoch=0, context_id="ctx-1", turn_id="turn-1", blocks=tuple(blocks))
    )
    assert len(snapshot.blocks) <= MAX_SNAPSHOT_BLOCKS
    assert sum(len(block.text) for block in snapshot.blocks) <= MAX_SNAPSHOT_TOTAL_CHARS
    ids = [block.block_id for block in snapshot.blocks]
    assert ids[0] == "live_input_1"
    assert ids[-2:] == ["live_input_2", "live_reply_final"]
    assert "tool-39" in ids


async def test_external_drafts_long_turn_evicts_old_tools_and_preserves_steered_input_and_reply(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    agent, session_id, owner = await _setup_external_owner(
        db_conn, aops_pool, database, tmp_path, harness="antigravity", sealed=False
    )
    opening_id, opening_key = _insert_claimed_inbound(db_conn, agent, "Start long eval")
    steered_id, steered_key = _insert_claimed_inbound(db_conn, agent, "Status check?")
    clock = Clock(
        ClockConfig("UTC", None, False),
        timers=SYSTEM_TIMERS,
        now=lambda: datetime(2026, 12, 3, 8, 0, tzinfo=UTC),
    )

    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.PREFIX,
        emitted.append,
        None,
        bus=event_bus,
        clock=clock,
    )
    await observer.observe(TurnStarted("long-1", TurnOrigin.INPUT, (opening_key,), 1), session_id)
    for step in range(200):
        await observer.observe(HarnessReasoningDelta("long-1", f"think {step}", None), session_id)
        await observer.observe(
            ToolUse("long-1", f"tc-{step}", "run_command", {"CommandLine": f"echo {step}"}),
            session_id,
        )
        await observer.observe(
            ToolResult("long-1", f"tc-{step}", False, f"ok {step}\n"), session_id
        )

    await observer.observe(InputInContext(steered_key, "long-1", 1), session_id)
    await observer.observe(
        TextDelta("long-1", "MEIVA_DISPLAY_TO_USER\nEval is running smoothly.", None),
        session_id,
    )
    await observer.observe(
        AssistantText("long-1", "MEIVA_DISPLAY_TO_USER\nEval is running smoothly.", generation=1),
        session_id,
    )

    drafts = [TimelineDraft.model_validate_json(raw) for raw in emitted]
    assert [d.inbound_id for d in _drafts_by_kind(drafts, "input")] == [opening_id, steered_id]
    assert [d.text for d in _drafts_by_kind(drafts, "reply", nonempty=True)] == [
        "MEIVA_DISPLAY_TO_USER\nEval is running smoothly."
    ]

    snapshot = await read_live_drafts(event_bus, agent)
    assert snapshot is not None
    assert [b.inbound_id for b in snapshot.blocks if b.kind == "input"] == [opening_id, steered_id]
    assert [b.text for b in snapshot.blocks if b.kind == "reply"] == [
        "MEIVA_DISPLAY_TO_USER\nEval is running smoothly."
    ]


async def test_spec_section3_next_block_after_visible_reply_and_mid_turn_input_live_and_persisted(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    agent, session_id, owner = await _setup_external_owner(
        db_conn, aops_pool, database, tmp_path, harness="claude_code", sealed=False
    )
    _, opening_key = _insert_claimed_inbound(db_conn, agent, "Start")
    _, steered_key = _insert_claimed_inbound(db_conn, agent, "Also check logs")
    t0 = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    now_box = [t0]
    clock = Clock(ClockConfig("UTC", None, False), timers=SYSTEM_TIMERS, now=lambda: now_box[0])
    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool, owner, UserDeliveryMode.PREFIX, emitted.append, None, bus=event_bus, clock=clock
    )
    await observer.observe(TurnStarted("t-s3", TurnOrigin.INPUT, (opening_key,), 1), session_id)
    now_box[0] = t0 + timedelta(seconds=2)
    await observer.observe(ReasoningText("t-s3", "first plan"), session_id)
    now_box[0] = t0 + timedelta(seconds=4)
    await observer.observe(AssistantText("t-s3", "Visible progress reply"), session_id)
    now_box[0] = t0 + timedelta(seconds=6)
    await observer.observe(ReasoningText("t-s3", "continuing after visible reply"), session_id)
    now_box[0] = t0 + timedelta(seconds=7)
    await observer.observe(InputInContext(steered_key, "t-s3", 1), session_id)
    now_box[0] = t0 + timedelta(seconds=9)
    await observer.observe(AssistantText("t-s3", "Final reply after steer"), session_id)
    await observer.observe(_completed("t-s3", session_id), session_id)

    done_live = [d for d in (TimelineDraft.model_validate_json(r) for r in emitted) if d.done]
    live_by_text = {d.text: d for d in done_live if d.text}
    assert (
        live_by_text["continuing after visible reply"].started_at
        == live_by_text["Visible progress reply"].ended_at
        == format_utc_ms(t0 + timedelta(seconds=4))
    )
    assert (
        live_by_text["Also check logs"].started_at
        == live_by_text["Also check logs"].ended_at
        == format_utc_ms(t0 + timedelta(seconds=7))
    )
    assert (
        live_by_text["Final reply after steer"].started_at
        == live_by_text["Also check logs"].ended_at
        == format_utc_ms(t0 + timedelta(seconds=7))
    )


async def test_spec_section4_turn_end_closes_all_open_blocks_before_finish(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    agent, session_id, owner = await _setup_external_owner(
        db_conn, aops_pool, database, tmp_path, harness="codex", sealed=False
    )
    _, opening_key = _insert_claimed_inbound(db_conn, agent, "Run failing tool")
    t0 = datetime(2026, 12, 4, 5, 10, 0, tzinfo=UTC)
    now_box = [t0]
    clock = Clock(ClockConfig("UTC", None, False), timers=SYSTEM_TIMERS, now=lambda: now_box[0])
    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool, owner, UserDeliveryMode.PREFIX, emitted.append, None, bus=event_bus, clock=clock
    )
    await observer.observe(TurnStarted("t-s4", TurnOrigin.INPUT, (opening_key,), 1), session_id)
    now_box[0] = t0 + timedelta(seconds=1)
    await observer.observe(ToolUse("t-s4", "tc-open", "bash", {"cmd": "sleep 60"}), session_id)
    now_box[0] = t0 + timedelta(seconds=5)
    await observer.observe(TurnFaulted("t-s4", "interrupted"), session_id)
    drafts = [TimelineDraft.model_validate_json(r) for r in emitted]
    tool_result_done = [d for d in drafts if d.kind == "tool_result" and d.done is True]
    assert len(tool_result_done) == 1
    assert tool_result_done[0].ended_at == format_utc_ms(t0 + timedelta(seconds=5))
    turn_ended_before = db_conn.execute(
        "SELECT COUNT(*) FROM agent_runtime_events WHERE agent_id=%s AND kind='turn_ended'",
        (agent,),
    ).fetchone()
    assert turn_ended_before is not None and turn_ended_before[0] == 1
    await observer.finish(force=True)
    turn_ended_after = db_conn.execute(
        "SELECT COUNT(*) FROM agent_runtime_events WHERE agent_id=%s AND kind='turn_ended'",
        (agent,),
    ).fetchone()
    assert turn_ended_after is not None and turn_ended_after[0] == 1
    _, next_key = _insert_claimed_inbound(db_conn, agent, "Continue later")
    now_box[0] = t0 + timedelta(minutes=10)
    await observer.observe(TurnStarted("t-next", TurnOrigin.INPUT, (next_key,), 2), session_id)
    assert db_conn.execute(
        "SELECT ended_at FROM agent_runtime_events WHERE agent_id=%s AND kind='turn_ended'",
        (agent,),
    ).fetchall() == [(t0 + timedelta(seconds=5),)]
    await observer.finish(force=True)
