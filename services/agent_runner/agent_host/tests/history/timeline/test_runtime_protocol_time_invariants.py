from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import ChannelVersions, CheckpointMetadata, empty_checkpoint
from psycopg.rows import DictRow
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, TypeAdapter

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from agent.runtime.native.seal import NATIVE_TIMELINE_TURN, NATIVE_TIMELINE_TURN_STARTED_AT
from base.agents.context.external_attachment.state_channels import CompactState
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.messages.harness_input_key import INPUT_KEY_FIELD
from base.agents.messages.kwargs import MeivaMsgType
from base.agents.runtime_events.live_drafts import RuntimeDraftSnapshot, read_live_drafts
from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.runtime_event import ActiveDraftBlock, format_utc_ms, parse_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.db import Database, create_agent
from base.events.live import projection as live_ev
from base.events.live.bus import EventBus
from base.lm import harness as lh
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
)
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.turn_identity import HostedTurnResources, NativeTurn
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.runtime_timeline import TimelineScope, close_dangling_turn
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT, ReadBudget
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    PreparedSource,
    SourceCandidate,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts, NativeDrafts
from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter
from services.agent_runner.agent_host.timeline.runtime_timeline_effects import (
    run_publication_worker,
)

_BUDGET = ReadBudget(max_bytes=128 * 1024, max_rows=256, max_prefix_bytes=128 * 1024)
_RFC3339_MS_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_CONTENT_KINDS = frozenset({"input", "reasoning", "tool_call", "tool_result", "reply", "narration"})
type _TurnTimes = tuple[datetime, datetime, datetime, datetime, datetime, datetime]
type _TimedBlock = tuple[str, str | None, datetime, datetime]


async def _no_wakes(
    _conn: psycopg.AsyncConnection, _source: PreparedSource, _facts: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    return ()


class _SteppableClock:
    def __init__(self, initial: datetime) -> None:
        self._now = initial

    def set(self, at: datetime) -> None:
        self._now = at

    def now(self) -> datetime:
        return self._now

    def clock(self) -> Clock:
        return Clock(ClockConfig("UTC", None, False), timers=SYSTEM_TIMERS, now=self.now)


async def _noop_stop(_verb: Literal["restart", "terminate"] | None) -> None:
    return None


def _make_turn_times(t0: datetime) -> _TurnTimes:
    return (
        t0,
        t0 + timedelta(seconds=3, milliseconds=400),
        t0 + timedelta(seconds=5, milliseconds=100),
        t0 + timedelta(seconds=8, milliseconds=700),
        t0 + timedelta(seconds=11, milliseconds=200),
        t0 + timedelta(seconds=14, milliseconds=600),
    )


def _seed_agent_stream(
    db_conn: psycopg.Connection, *, harness: str, machine: str, session_id: str | None = None
) -> tuple[int, UUID]:
    agent, ctx_id = create_agent(db_conn), uuid4()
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
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) VALUES (%s,0,%s,true)",
            (agent, ctx_id),
        )
    return agent, ctx_id


def _assert_rfc3339_ms(raw: str | None) -> datetime:
    assert raw is not None
    assert _RFC3339_MS_UTC.match(raw), f"expected UTC ms RFC 3339 timestamp, got {raw!r}"
    return parse_utc_ms(raw)


def _assert_turn_block_order(
    blocks: Sequence[_TimedBlock], *, turn_start: datetime, label: str
) -> datetime:
    prev_end: datetime | None = None
    call_ends: dict[str, datetime] = {}
    last_call_end: datetime | None = None
    cursor = turn_start
    for kind, block_id, raw_s, raw_e in blocks:
        s, e = raw_s.astimezone(UTC), raw_e.astimezone(UTC)
        assert e >= s
        if prev_end is not None:
            assert e >= prev_end
        prev_end = e
        if kind == "tool_call":
            if block_id is not None:
                call_ends[block_id] = e
            last_call_end = e
            assert s == cursor
        elif kind == "tool_result":
            expected = call_ends.get(block_id, last_call_end) if block_id else last_call_end
            if expected is not None:
                assert s == expected, f"{label} tool_result started_at {s} != {expected}"
        elif kind in ("reasoning", "reply", "narration"):
            assert s == cursor
        cursor = max(cursor, e)
    return cursor


def _assert_i1_live(
    drafts: Sequence[live_ev.TimelineDraft],
    snapshot: RuntimeDraftSnapshot,
    *,
    turn_started_at: datetime,
) -> None:
    assert drafts
    for d in drafts:
        s = _assert_rfc3339_ms(d.started_at)
        if d.done is True:
            assert _assert_rfc3339_ms(d.ended_at) >= s
        else:
            assert d.ended_at is None

    assert snapshot.blocks
    timed: list[_TimedBlock] = []
    for b in snapshot.blocks:
        assert b.done is True
        timed.append(
            (b.kind, b.block_id, _assert_rfc3339_ms(b.started_at), _assert_rfc3339_ms(b.ended_at))
        )
    _ = _assert_turn_block_order(timed, turn_start=turn_started_at, label="live")


def _assert_i1_persisted(rows: Sequence[_TimedBlock]) -> None:
    assert rows
    opened = [r for r in rows if r[0] == "turn_opened"]
    ended = [r for r in rows if r[0] == "turn_ended"]
    assert len(opened) == 1 and len(ended) == 1
    turn_start = opened[0][2].astimezone(UTC)
    assert opened[0][3].astimezone(UTC) == turn_start
    content = [r for r in rows if r[0] not in ("turn_opened", "turn_ended")]
    cursor = _assert_turn_block_order(content, turn_start=turn_start, label="persisted")
    assert ended[0][3].astimezone(UTC) >= cursor


def _assert_i2_parity(
    live_blocks: Sequence[ActiveDraftBlock], persisted_content: Sequence[_TimedBlock]
) -> None:
    live = {
        (block.kind, block.block_id): (
            parse_utc_ms(block.started_at),
            _assert_rfc3339_ms(block.ended_at),
        )
        for block in live_blocks
    }
    persisted = {(kind, key): (start, end) for kind, key, start, end in persisted_content}
    assert len(live) == len(live_blocks)
    assert len(persisted) == len(persisted_content)
    assert live == persisted


def _load_persisted_rows(db_conn: psycopg.Connection, agent: int) -> list[_TimedBlock]:
    return [
        (str(kind), str(bid) if bid is not None else None, s, e)
        for kind, bid, s, e in db_conn.execute(
            "SELECT kind, block_id, started_at, ended_at FROM agent_runtime_events "
            "WHERE agent_id=%s ORDER BY seq",
            (agent,),
        ).fetchall()
        if isinstance(s, datetime) and isinstance(e, datetime)
    ]


def _drive_native_live(
    drafts_writer: NativeDrafts, step_clock: _SteppableClock, agent: int, times: _TurnTimes
) -> list[live_ev.TimelineDraft]:
    t0, t_r1, t_c1, t_e1, t_r2, t_rep = times
    emitted: list[str] = []
    steps: list[tuple[datetime | None, BaseModel]] = [
        (t0 + timedelta(milliseconds=700), live_ev.ReasoningStart(agent_id=agent, item_id="1.0")),
        (None, live_ev.ReasoningDelta(agent_id=agent, item_id="1.0", content="plan step")),
        (t_r1, live_ev.CodeStart(agent_id=agent, item_id="1.1")),
        (None, live_ev.CodeDelta(agent_id=agent, item_id="1.1", content="print('hi')")),
        (t_c1, live_ev.ExecStart(agent_id=agent, item_id="2.0")),
        (None, live_ev.ExecOutputChunk(agent_id=agent, item_id="2.0", content="hi\n")),
        (t_e1, live_ev.ExecOutput(agent_id=agent, item_id="2.0", content="hi\n")),
        (None, live_ev.ReasoningStart(agent_id=agent, item_id="3.0")),
        (None, live_ev.ReasoningDelta(agent_id=agent, item_id="3.0", content="summarize")),
        (t_r2, live_ev.ChatStart(agent_id=agent, item_id="3.1")),
        (None, live_ev.ChatDelta(agent_id=agent, item_id="3.1", content="All done")),
        (t_rep, live_ev.LLMDone(agent_id=agent)),
    ]
    for at, ev in steps:
        if at is not None:
            step_clock.set(at)
        drafts_writer(ev.model_dump_json(), emitted.append)
    return [live_ev.TimelineDraft.model_validate_json(raw) for raw in emitted]


def _native_turn_messages(times: _TurnTimes) -> list[BaseMessage]:
    t0, _, t_c1, t_e1, _, t_rep = times
    return [
        HumanMessage(
            id="in-1",
            content="say hi",
            additional_kwargs={
                "meiva_msg_type": MeivaMsgType.INBOUND.value,
                "meiva_source": "user",
                "meiva_created_at": format_utc_ms(t0),
            },
        ),
        AIMessage(
            id="ai-1",
            content=[{"type": "thinking", "thinking": "plan step"}],
            tool_calls=[{"id": "tc-1", "name": "python_repl", "args": {"code": "print('hi')"}}],
            additional_kwargs={
                "meiva_created_at": format_utc_ms(t_c1),
            },
        ),
        ToolMessage(
            id="tool-1",
            tool_call_id="tc-1",
            content="hi\n",
            additional_kwargs={
                "meiva_msg_type": MeivaMsgType.EXEC_OUTPUT.value,
                "meiva_created_at": format_utc_ms(t_e1),
            },
        ),
        AIMessage(
            id="ai-2",
            content=[
                {"type": "thinking", "thinking": "summarize"},
                {"type": "text", "text": "All done"},
            ],
            additional_kwargs={
                "meiva_created_at": format_utc_ms(t_rep),
            },
        ),
    ]


@pytest.mark.parametrize("context_version", [0, 2])
async def test_i1_and_i2_native_live_snapshot_and_persisted_equal(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    context_version: int,
) -> None:
    t0 = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    times = _make_turn_times(t0)
    agent, ctx_id = _seed_agent_stream(db_conn, harness="meiva", machine="inv-native-host")
    _ = insert(db_conn, agent)
    host = uuid4()
    owner = await admit_hosted_runtime(aops_pool, agent, "inv-native-host", host, db=database)
    assert owner is not None and owner.write_lease is not None
    lease = owner.write_lease

    step_clock = _SteppableClock(t0)
    scope = TimelineScope(0, ctx_id, UserDeliveryMode.NAIVE.value, reference_ready=True)
    native_turn = NativeTurn(agent, lease.id, 1, _noop_stop, started_at=t0)
    native_turn.context_version = context_version
    resources = HostedTurnResources(native_turn=native_turn)
    observations = ObservationLedger(128)
    drafts_writer = NativeDrafts(
        scope, lease, resources, bus=event_bus, clock=step_clock.clock(), observations=observations
    )
    live_drafts = _drive_native_live(drafts_writer, step_clock, agent, times)
    await drafts_writer.flush_snapshot()

    snapshot = await read_live_drafts(event_bus, agent)
    assert snapshot is not None
    _assert_i1_live(live_drafts, snapshot, turn_started_at=t0)
    await drafts_writer.finish()
    assert await read_live_drafts(event_bus, agent) is None

    async def noop_publish(_agent_id: int, _head: int) -> None:
        return None

    checkpointer = await build_checkpointer(
        aops_pool,
        checkpoint_interval=1,
        expected_owner=host,
        stage_timeline=NativeTimelineWriter(UserDeliveryMode.NAIVE, step_clock.now, observations),
        publish_timeline=noop_publish,
    )
    msgs = _native_turn_messages(times)
    checkpoint = empty_checkpoint()
    versions: ChannelVersions = {"messages": "1", "compact": "1"}
    checkpoint["channel_values"]["compact"] = CompactState(version=context_version)
    checkpoint["channel_values"]["messages"] = msgs
    checkpoint["channel_versions"].update(versions)
    cfg = {
        "thread_id": str(agent),
        "checkpoint_ns": "",
        NATIVE_TIMELINE_TURN: 1,
        NATIVE_TIMELINE_TURN_STARTED_AT: t0,
    }
    _ = await checkpointer.aput(
        bind_checkpoint_incarnation({"configurable": cfg}, owner),
        checkpoint,
        cast(CheckpointMetadata, {"source": "loop", "step": 1}),
        versions,
    )
    async with aops_pool.connection() as conn, conn.transaction():

        async def _load() -> list[BaseMessage]:
            return msgs

        _ = await NativeTimelineWriter(UserDeliveryMode.NAIVE, system_clock().now)(
            cast(psycopg.AsyncConnection[DictRow], conn),
            owner,
            checkpoint["id"],
            1,
            _load,
            final=True,
            turn_started_at=t0,
        )

    persisted_rows = _load_persisted_rows(db_conn, agent)
    _assert_i1_persisted(persisted_rows)
    persisted = [r for r in persisted_rows if r[0] in _CONTENT_KINDS and r[0] != "input"]
    _assert_i2_parity(snapshot.blocks, persisted)


_RECORDINGS = Path(__file__).resolve().parents[6] / "tests/fixtures/runtime_timeline/recorded"
_RECORDED_HARNESSES = ("antigravity", "claude_code", "codex")
_BRIDGE_TYPES = {
    event.__name__: TypeAdapter(event)
    for event in (
        lh.TurnStarted,
        lh.InputInContext,
        lh.ReasoningDelta,
        lh.ReasoningText,
        lh.TextDelta,
        lh.TextBlockCompleted,
        lh.AssistantText,
        lh.ToolUse,
        lh.ToolResult,
        lh.TurnCompleted,
    )
}


def _recording(harness: str) -> list[tuple[datetime, lh.BridgeEvent]]:
    events: list[tuple[datetime, lh.BridgeEvent]] = []
    for line in (_RECORDINGS / harness / "bridge.jsonl").read_text().splitlines():
        frame = json.loads(line)
        event = _BRIDGE_TYPES[frame["kind"]].validate_python(frame["event"])
        events.append((datetime.fromisoformat(frame["observed_at"]), event))
    return events


async def _register_record(
    db_conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    database: Database,
    record_path: Path,
    *,
    harness: str,
    session_id: str,
    input_key: str,
    observations: ObservationLedger,
    at: datetime,
) -> tuple[int, str, RuntimeIncarnation, RecordStore]:
    machine, binding_id = f"inv-ext-{harness}", uuid4()
    agent, _ = _seed_agent_stream(db_conn, harness=harness, machine=machine, session_id=session_id)
    with db_conn.transaction():
        _ = db_conn.execute(
            """
            INSERT INTO inbound_messages (agent_id, content, kind, source, status, created_at,
                                          claimed_at, payload)
            VALUES (%s, 'Recorded timeline request', 'chat', 'user', 'claimed', %s, %s,
                    jsonb_build_object(%s::text, %s::text))
            """,
            (agent, at, at, INPUT_KEY_FIELD, input_key),
        )
    owner = await admit_hosted_runtime(pool, agent, machine, uuid4(), db=database)
    assert owner is not None
    record_path.write_text("", encoding="utf-8")
    store = RecordStore(
        pool,
        produce_timeline=RecordTimeline(UserDeliveryMode.NAIVE, UnreadRows(), observations),
        observations=observations,
    )
    binding = BindingSpec(binding_id, agent, 0, session_id, harness, machine, 0, 1)
    assert await store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(
                "record", session_id, record_path, "jsonl-v1", ZERO_CUT, ZERO_CUT, ZERO_CUT
            ),
        ),
        writer_closed=True,
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE runtime_source_watermarks SET seal_id=%s WHERE binding_id=%s",
            (uuid4(), binding_id),
        )
    return agent, machine, owner, store


def _fill_record(path: Path, harness: str) -> None:
    source = _RECORDINGS / harness
    path.write_bytes((source / "record.jsonl").read_bytes())
    sidecar = source / "meiva-inputs.jsonl"
    if sidecar.exists():
        inputs_path(path).write_bytes(sidecar.read_bytes())


def _recover_record(store: RecordStore, batch_rows: int) -> OwnerRecordRecovery:
    budget = ReadBudget(max_bytes=128 * 1024, max_rows=batch_rows)
    return OwnerRecordRecovery(
        RecordRecovery(store, budget=budget, scan_limit=10, check_interval_s=0.0),
        _no_wakes,
        uuid4,
    )


@pytest.mark.parametrize("harness", _RECORDED_HARNESSES)
@pytest.mark.parametrize(
    ("batch_rows", "finish_first"),
    [(1, False), (2, True), (256, False), (seeded_rng(9499).randint(3, 8), True)],
)
async def test_i1_i2_real_cli_record_matches_live_by_block_identity(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    harness: str,
    batch_rows: int,
    finish_first: bool,
) -> None:
    events = _recording(harness)
    t0, opened = events[0]
    _, ended = events[-1]
    assert isinstance(opened, lh.TurnStarted) and len(opened.keys) == 1
    assert isinstance(ended, lh.TurnCompleted) and ended.session_id is not None
    record_path = tmp_path / "transcript_full.jsonl"
    observations = ObservationLedger(128)
    agent, machine, owner, store = await _register_record(
        db_conn,
        aops_pool,
        database,
        record_path,
        harness=harness,
        session_id=ended.session_id,
        input_key=opened.keys[0],
        observations=observations,
        at=t0,
    )
    clock, emitted = _SteppableClock(t0), list[str]()
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        emitted.append,
        None,
        bus=event_bus,
        clock=clock.clock(),
        observations=observations,
    )
    for at, event in events:
        clock.set(at)
        await observer.observe(event, ended.session_id)
    snapshot = await read_live_drafts(event_bus, agent)
    assert snapshot is not None
    drafts = [live_ev.TimelineDraft.model_validate_json(raw) for raw in emitted]
    _assert_i1_live(drafts, snapshot, turn_started_at=parse_utc_ms(format_utc_ms(t0)))
    if finish_first:
        await observer.finish(force=True)
    _fill_record(record_path, harness)
    await _recover_record(store, batch_rows).recover(owner, machine)
    if not finish_first:
        await observer.finish(force=True)
    assert await read_live_drafts(event_bus, agent) is None
    persisted_rows = _load_persisted_rows(db_conn, agent)
    _assert_i1_persisted(persisted_rows)
    persisted = [row for row in persisted_rows if row[0] in _CONTENT_KINDS]
    _assert_i2_parity(snapshot.blocks, persisted)
    coverage = observations.take_coverage(snapshot.turn_id)
    assert (coverage.observed, coverage.matched, coverage.file_derived, coverage.unmatched) == (
        len(snapshot.blocks),
        len(snapshot.blocks),
        0,
        0,
    )
    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s AND started_at IS NULL",
        (agent,),
    ).fetchone() == (0,)


@pytest.mark.parametrize("harness", ["antigravity", "codex"])
async def test_crash_recovery_uses_real_record_before_closing_turn(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
    harness: str,
) -> None:
    events = _recording(harness)
    t0, opened = events[0]
    _, completed = events[-1]
    assert isinstance(opened, lh.TurnStarted) and isinstance(completed, lh.TurnCompleted)
    session = completed.session_id
    assert session is not None
    record_path = tmp_path / "transcript_full.jsonl"
    agent, machine, owner, store = await _register_record(
        db_conn,
        aops_pool,
        database,
        record_path,
        harness=harness,
        session_id=session,
        input_key=opened.keys[0],
        observations=ObservationLedger(128),
        at=t0,
    )
    clock = _SteppableClock(t0)
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        lambda _raw: None,
        None,
        clock=clock.clock(),
        observations=ObservationLedger(128),
    )
    await observer.observe(opened, session)
    _fill_record(record_path, harness)
    await _recover_record(store, 1).recover(owner, machine)
    assert await close_dangling_turn(aops_pool, owner, UserDeliveryMode.NAIVE) is not None
    rows = _load_persisted_rows(db_conn, agent)
    by_kind = {kind: (started, ended) for kind, _, started, ended in rows}
    start, end = by_kind["reply"]
    assert by_kind["turn_opened"][0] <= start <= end <= by_kind["turn_ended"][1]
    if harness == "antigravity":
        assert end == datetime(2026, 12, 4, 8, 20, 39, tzinfo=UTC)
    else:
        result_start, result_end = by_kind["tool_result"]
        assert result_start == by_kind["tool_call"][1] < result_end
    assert by_kind["turn_ended"][1] == max(row[3] for row in rows[:-1])


@pytest.mark.parametrize("harness", _RECORDED_HARNESSES)
@pytest.mark.parametrize("observe_reply", [True, False])
async def test_reply_is_published_before_an_unfinished_tool_closes(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    harness: str,
    observe_reply: bool,
) -> None:
    events = _recording(harness)
    t0, opened = events[0]
    _, completed = events[-1]
    assert isinstance(opened, lh.TurnStarted) and isinstance(completed, lh.TurnCompleted)
    session = completed.session_id
    assert session is not None
    record_path = tmp_path / "transcript_full.jsonl"
    observations = ObservationLedger(128)
    agent, machine, owner, store = await _register_record(
        db_conn,
        aops_pool,
        database,
        record_path,
        harness=harness,
        session_id=session,
        input_key=opened.keys[0],
        observations=observations,
        at=t0,
    )
    clock = _SteppableClock(t0)
    recovery = _recover_record(store, 2)
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        lambda _raw: None,
        None,
        clock=clock.clock(),
        observations=observations,
        ingest=partial(recovery.seal_live, owner, machine),
        bus=event_bus,
    )
    await _replay_before_terminal(
        observer, events, clock, session, record_path, harness, observe_reply=observe_reply
    )
    await _assert_early_publication(db_conn, database, event_bus, agent, machine, clock)
    reply = next(row for row in _load_persisted_rows(db_conn, agent) if row[0] == "reply")
    if observe_reply:
        snapshot = await read_live_drafts(event_bus, agent)
        assert snapshot is not None and all(block.kind != "reply" for block in snapshot.blocks)
    else:
        assert parse_utc_ms(format_utc_ms(t0)) <= reply[2] <= reply[3] <= clock.now()
    for _, event in events:
        if isinstance(event, (lh.ToolResult, lh.TurnCompleted)):
            clock.set(clock.now() + timedelta(seconds=1))
            await observer.observe(event, session)
    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s AND kind='tool_result'",
        (agent,),
    ).fetchone() == (1,)
    await observer.finish(force=True)


async def _replay_before_terminal(
    observer: ExternalDrafts,
    events: list[tuple[datetime, lh.BridgeEvent]],
    clock: _SteppableClock,
    session: str,
    record_path: Path,
    harness: str,
    *,
    observe_reply: bool,
) -> None:
    for at, event in events:
        if isinstance(event, (lh.ToolResult, lh.TurnCompleted)):
            continue
        if not observe_reply and isinstance(
            event, (lh.AssistantText, lh.TextBlockCompleted, lh.TextDelta)
        ):
            continue
        clock.set(at)
        if observe_reply and event is events[-2][1]:
            _fill_record(record_path, harness)
        await observer.observe(event, session)
    if not observe_reply:
        _fill_record(record_path, harness)
        _ = await observer.flush_completed()


async def _assert_early_publication(
    conn: psycopg.Connection,
    database: Database,
    bus: EventBus,
    agent: int,
    machine: str,
    clock: _SteppableClock,
) -> None:
    assert conn.execute(
        "SELECT kind FROM agent_runtime_events WHERE agent_id=%s AND kind IN ('reply','tool_result')",
        (agent,),
    ).fetchall()
    assert conn.execute(
        "SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s AND kind='tool_result'",
        (agent,),
    ).fetchone() == (0,)
    worker = asyncio.create_task(
        run_publication_worker(database, clock.clock(), bus, machine, interval=0.05, budget=10),
    )
    try:
        async with asyncio.timeout(5):
            while not conn.execute(
                "SELECT 1 FROM agent_publications WHERE agent_id=%s AND runtime_source_key IS NOT NULL",
                (agent,),
            ).fetchone():
                await asyncio.sleep(0.01)
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


async def test_native_publishes_reply_while_a_tool_output_is_open(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
) -> None:
    machine = "inv-native-early-reply"
    t0 = datetime(2026, 12, 4, 5, tzinfo=UTC)
    agent, context = _seed_agent_stream(db_conn, harness="meiva", machine=machine)
    _ = insert(db_conn, agent)
    owner = await admit_hosted_runtime(aops_pool, agent, machine, uuid4(), db=database)
    assert owner is not None and owner.write_lease is not None
    lease = owner.write_lease
    clock, observations = _SteppableClock(t0), ObservationLedger(64)
    resources = HostedTurnResources(
        native_turn=NativeTurn(agent, lease.id, 1, _noop_stop, started_at=t0)
    )
    drafts = NativeDrafts(
        TimelineScope(0, context, UserDeliveryMode.NAIVE.value, True),
        lease,
        resources,
        clock=clock.clock(),
        observations=observations,
    )

    def no_frame(_raw: str) -> None:
        return None

    stages = (
        live_ev.CodeStart(agent_id=agent, item_id="0.0"),
        live_ev.CodeDelta(agent_id=agent, item_id="0.0", content="print('tool output')"),
        live_ev.ExecStart(agent_id=agent, item_id="2.0", call_item_id="0.0"),
        live_ev.ChatStart(agent_id=agent, item_id="1.0"),
        live_ev.ChatDelta(agent_id=agent, item_id="1.0", content="Visible while the tool runs."),
        live_ev.LLMDone(agent_id=agent),
    )
    for offset, frame in enumerate(stages, 1):
        clock.set(t0 + timedelta(seconds=offset))
        drafts(frame.model_dump_json(), no_frame)
    config = bind_checkpoint_incarnation(
        {
            "configurable": {
                "thread_id": str(agent),
                "checkpoint_ns": "",
                NATIVE_TIMELINE_TURN: 1,
                NATIVE_TIMELINE_TURN_STARTED_AT: t0,
            }
        },
        owner,
    )
    saver = await build_checkpointer(
        aops_pool,
        checkpoint_interval=1,
        expected_owner=owner.owner,
        stage_timeline=NativeTimelineWriter(UserDeliveryMode.NAIVE, clock.now, observations),
    )
    messages = [
        AIMessage(
            id="ongoing-call",
            content="",
            tool_calls=[
                {
                    "id": "tool-call",
                    "name": "execute_code",
                    "args": {"code": "print('tool output')"},
                }
            ],
        ),
        AIMessage(id="early-reply", content="Visible while the tool runs."),
    ]
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"]["messages"] = messages
    versions: ChannelVersions = {"messages": "1"}
    checkpoint["channel_versions"].update(versions)
    _ = await saver.aput(config, checkpoint, CheckpointMetadata(source="loop", step=1), versions)
    await _assert_early_publication(db_conn, database, event_bus, agent, machine, clock)
    assert drafts.close_open_blocks(no_frame)
    await drafts.finish()
