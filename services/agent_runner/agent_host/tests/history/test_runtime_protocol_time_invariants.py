from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import ChannelVersions, CheckpointMetadata, empty_checkpoint
from psycopg.rows import DictRow
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from agent.runtime.native.seal import NATIVE_TIMELINE_TURN, NATIVE_TIMELINE_TURN_STARTED_AT
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.messages.harness_input_key import row_input_key
from base.agents.messages.kwargs import MeivaMsgType
from base.agents.runtime_events import reader
from base.agents.runtime_events.live_drafts import RuntimeDraftSnapshot, read_live_drafts
from base.api_contracts.runtime_event import ActiveDraftBlock, format_utc_ms, parse_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.db import Database, create_agent
from base.events.live import projection as live_ev
from base.events.live.bus import EventBus
from base.lm import harness as lh
from base.lm.harness.antigravity.timing_store import store_timings
from base.lm.harness.antigravity.trajectory import parse_trajectory
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.turn_identity import HostedTurnResources, NativeTurn
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.runtime_timeline import TimelineScope
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT, ReadBudget
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    PreparedSource,
    SourceCandidate,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts, NativeDrafts
from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter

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
    live_blocks: Sequence[ActiveDraftBlock],
    persisted_content: Sequence[_TimedBlock],
    *,
    tolerance_s: float,
    harness: str,
) -> None:
    assert [b.kind for b in live_blocks] == [r[0] for r in persisted_content]
    for idx, (live_b, (kind, _bid, p_start, p_end)) in enumerate(
        zip(live_blocks, persisted_content, strict=True)
    ):
        l_start = parse_utc_ms(live_b.started_at)
        assert live_b.ended_at is not None
        l_end = parse_utc_ms(live_b.ended_at)
        start_diff = abs((l_start - p_start.astimezone(UTC)).total_seconds())
        end_diff = abs((l_end - p_end.astimezone(UTC)).total_seconds())
        assert start_diff <= tolerance_s, (
            f"[{harness}] block[{idx}] {kind} start drift {start_diff:.3f}s"
        )
        assert end_diff <= tolerance_s, f"[{harness}] block[{idx}] {kind} end drift {end_diff:.3f}s"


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
        (t0, live_ev.ReasoningStart(agent_id=agent, item_id="1.0")),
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
    t0, t_r1, t_c1, t_e1, t_r2, t_rep = times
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
                "meiva_block_ended_at": {"0": format_utc_ms(t_r1), "1": format_utc_ms(t_c1)},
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
                "meiva_block_ended_at": {"0": format_utc_ms(t_r2), "1": format_utc_ms(t_rep)},
            },
        ),
    ]


async def test_i1_and_i2_native_live_snapshot_and_persisted_within_1s(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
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
    resources = HostedTurnResources(
        native_turn=NativeTurn(agent, lease.id, 1, _noop_stop, started_at=t0)
    )
    drafts_writer = NativeDrafts(scope, lease, resources, bus=event_bus, clock=step_clock.clock())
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
        stage_timeline=NativeTimelineWriter(UserDeliveryMode.NAIVE),
        publish_timeline=noop_publish,
    )
    msgs = _native_turn_messages(times)
    checkpoint = empty_checkpoint()
    versions: ChannelVersions = {"messages": "1"}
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

        _ = await NativeTimelineWriter(UserDeliveryMode.NAIVE)(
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
    _assert_i2_parity(snapshot.blocks, persisted, tolerance_s=1.0, harness="meiva")


def _claude_rows(
    session_id: str, cwd: Path, input_key: str, times: _TurnTimes
) -> list[dict[str, object]]:
    t0, t_r1, t_c1, t_res1, t_r2, t_rep = times
    base = {"isSidechain": False, "sessionId": session_id, "cwd": str(cwd)}

    def _msg(
        kind: str, uid: str, ts: datetime, msg: Mapping[str, object], **kw: object
    ) -> dict[str, object]:
        return {
            **base,
            "type": kind,
            "uuid": uid,
            "timestamp": format_utc_ms(ts),
            "message": msg,
            **kw,
        }

    def _asst(
        uid: str, ts: datetime, mid: str, idx: int, stop: str, content: list[object], **kw: object
    ) -> dict[str, object]:
        body = {
            "id": mid,
            "role": "assistant",
            "model": "claude-sonnet-5-5",
            "stop_reason": stop,
            "content": content,
        }
        return _msg("assistant", uid, ts, body, apiBlockIndex=idx, **kw)

    t1_ms, t2_ms = (
        int((t_r1 - t0).total_seconds() * 1000),
        int((t_r2 - t_res1).total_seconds() * 1000),
    )
    res_block = {
        "type": "tool_result",
        "tool_use_id": "tc-1",
        "content": "README.md\n",
        "is_error": False,
    }
    call_block = {"type": "tool_use", "id": "tc-1", "name": "Bash", "input": {"command": "ls -la"}}
    return [
        _msg(
            "user",
            wire_id("claude_code", input_key),
            t0,
            {"role": "user", "content": "Run ls and report"},
            promptId="prov-claude-1",
        ),
        _asst(
            "asst-think-1",
            t_r1,
            "msg-1",
            0,
            "tool_use",
            [{"type": "thinking", "thinking": "step 1 think", "signature": ""}],
            thinkingDurationMs=t1_ms,
        ),
        _asst("asst-call-1", t_c1, "msg-1", 1, "tool_use", [call_block]),
        _msg("user", "user-res-1", t_res1, {"role": "user", "content": [res_block]}),
        _asst(
            "asst-think-2",
            t_r2,
            "msg-2",
            0,
            "end_turn",
            [{"type": "thinking", "thinking": "step 2 think", "signature": ""}],
            thinkingDurationMs=t2_ms,
        ),
        _asst(
            "asst-reply-2",
            t_rep,
            "msg-2",
            1,
            "end_turn",
            [{"type": "text", "text": "Final answer"}],
        ),
    ]


def _codex_rows(
    session_id: str, cwd: Path, input_key: str, times: _TurnTimes
) -> list[dict[str, object]]:
    t0, t_r1, t_c1, t_res1, t_r2, t_rep = times

    def _item(
        ts: datetime, start: datetime, end: datetime, item: dict[str, object]
    ) -> dict[str, object]:
        payload = {
            "type": "item_completed",
            "turn_id": "prov-codex-1",
            "started_at_ms": int(start.timestamp() * 1000),
            "completed_at_ms": int(end.timestamp() * 1000),
            "item": item,
        }
        return {"timestamp": format_utc_ms(ts), "type": "event_msg", "payload": payload}

    exec_secs = (t_res1 - t_c1).total_seconds()
    cmd_item: dict[str, object] = {
        "type": "CommandExecution",
        "id": "tc-1",
        "command": ["/bin/zsh", "-lc", "ls -la"],
        "cwd": str(cwd),
        "status": "completed",
        "exit_code": 0,
        "aggregated_output": "README.md\n",
        "duration": {"secs": int(exec_secs), "nanos": int((exec_secs % 1) * 1_000_000_000)},
    }
    return [
        {
            "timestamp": format_utc_ms(t0),
            "type": "session_meta",
            "payload": {"id": session_id, "history_mode": "paginated"},
        },
        _item(
            t0,
            t0,
            t0,
            {
                "type": "UserMessage",
                "id": "u-1",
                "client_id": input_key,
                "content": [{"type": "text", "text": "Run ls and report"}],
            },
        ),
        _item(
            t_r1,
            t0,
            t_r1,
            {
                "type": "Reasoning",
                "id": "rs-1",
                "summary_text": ["step 1 think"],
                "raw_content": [],
            },
        ),
        _item(t_res1, t_c1, t_res1, cmd_item),
        _item(
            t_r2,
            t_res1,
            t_r2,
            {
                "type": "Reasoning",
                "id": "rs-2",
                "summary_text": ["step 2 think"],
                "raw_content": [],
            },
        ),
        _item(
            t_rep,
            t_r2,
            t_rep,
            {
                "type": "AgentMessage",
                "id": "msg-2",
                "content": [{"type": "Text", "text": "Final answer"}],
                "phase": "final_answer",
            },
        ),
        {
            "timestamp": format_utc_ms(t_rep),
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": "prov-codex-1"},
        },
    ]


def _write_antigravity_record(record_path: Path, input_key: str, times: _TurnTimes) -> None:
    t0, t_r1, t_c1, t_res1, t_r2, _t_rep = times

    def sec(dt: datetime) -> str:
        return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")

    def hdr(dt: datetime) -> str:
        return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    def traj_step(at: datetime, thought: str, dur: timedelta) -> dict[str, object]:
        return {
            "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
            "status": "CORTEX_STEP_STATUS_DONE",
            "metadata": {"createdAt": format_utc_ms(at)},
            "plannerResponse": {
                "thinking": thought,
                "thinkingDuration": f"{dur.total_seconds():.3f}s",
            },
        }

    rows: list[dict[str, object]] = [
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": sec(t0),
            "content": "Run ls and report",
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 0,
            "created_at": sec(t0),
            "thinking": "step 1 think",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls -la"}}],
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "created_at": sec(t_c1),
            "content": f"Created At: {hdr(t_c1)}\nCompleted At: {hdr(t_res1)}\nREADME.md\n",
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": sec(t_res1),
            "thinking": "step 2 think",
            "content": "Final answer",
        },
    ]
    record_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    ledger = inputs_path(record_path)
    record_sent_input(
        ledger,
        key=input_key,
        min_offset=0,
        text_sha256=text_sha256("Run ls and report"),
        image_count=0,
    )
    record_bound_inputs(ledger, {0: input_key})
    native = parse_trajectory(
        {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "numTotalSteps": 2,
            "trajectory": {
                "steps": [
                    traj_step(t0, "step 1 think", t_r1 - t0),
                    traj_step(t_res1, "step 2 think", t_r2 - t_res1),
                ]
            },
        }
    )
    store_timings(record_path, native)


def _write_multiblock_record(
    record_path: Path,
    *,
    harness: str,
    session_id: str,
    cwd: Path,
    input_key: str,
    times: _TurnTimes,
) -> None:
    record_path.parent.mkdir(parents=True, exist_ok=True)
    if harness == "antigravity":
        _write_antigravity_record(record_path, input_key, times)
        return
    rows = (
        _claude_rows(session_id, cwd, input_key, times)
        if harness == "claude_code"
        else _codex_rows(session_id, cwd, input_key, times)
    )
    record_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


async def _setup_external_env(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    record_path: Path,
    *,
    harness: str,
    t0: datetime,
) -> tuple[int, str, str, int, str, RuntimeIncarnation, RecordStore]:
    machine, session_id, binding_id = f"inv-ext-{harness}", str(uuid4()), uuid4()
    agent, _ = _seed_agent_stream(db_conn, harness=harness, machine=machine, session_id=session_id)
    with db_conn.transaction():
        inbound_row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source, status, created_at, claimed_at) "
            "VALUES (%s, 'Run ls and report', 'chat', 'user', 'claimed', %s, %s) RETURNING id",
            (agent, t0, t0),
        ).fetchone()
    assert inbound_row is not None and isinstance(inbound_row[0], int)
    inbound_id, input_key = inbound_row[0], row_input_key(inbound_row[0], None)
    owner = await admit_hosted_runtime(aops_pool, agent, machine, uuid4(), db=database)
    assert owner is not None
    record_path.write_text("", encoding="utf-8")
    store = RecordStore(
        aops_pool, produce_timeline=RecordTimeline(UserDeliveryMode.NAIVE, UnreadRows())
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
    return agent, machine, session_id, inbound_id, input_key, owner, store


async def _drive_external_live(
    observer: ExternalDrafts,
    step_clock: _SteppableClock,
    *,
    harness: str,
    session_id: str,
    input_key: str,
    times: _TurnTimes,
) -> None:
    t0, t_r1, t_c1, t_res1, t_r2, t_rep = times
    prov = "prov-codex-1" if harness == "codex" else None
    done = lh.TurnCompleted(
        turn_id="bridge-turn-1",
        session_id=session_id,
        text="Final answer",
        subtype="success",
        is_error=False,
        interrupted=False,
        stop_reason="end_turn",
        num_turns=1,
        duration_ms=int((t_rep - t0).total_seconds() * 1000),
        usage=lh.Usage(),
        cost_usd=None,
        cumulative_cost_usd=None,
        permission_denials=(),
        generation=1,
    )
    steps: list[tuple[datetime | None, lh.BridgeEvent]] = [
        (
            t0,
            lh.TurnStarted(
                "bridge-turn-1", lh.TurnOrigin.INPUT, (input_key,), 1, provider_turn_id=prov
            ),
        ),
        (None, lh.ReasoningDelta("bridge-turn-1", "step 1 think", None)),
        (t_r1, lh.ReasoningText("bridge-turn-1", "step 1 think")),
        (t_c1, lh.ToolUse("bridge-turn-1", "tc-1", "run_command", {"CommandLine": "ls -la"})),
        (t_res1, lh.ToolResult("bridge-turn-1", "tc-1", False, "README.md\n")),
        (None, lh.ReasoningDelta("bridge-turn-1", "step 2 think", None)),
        (t_r2, lh.ReasoningText("bridge-turn-1", "step 2 think")),
        (None, lh.TextDelta("bridge-turn-1", "Final answer", None)),
        (t_rep, lh.AssistantText("bridge-turn-1", "Final answer")),
        (None, done),
    ]
    for at, ev in steps:
        if at is not None:
            step_clock.set(at)
        await observer.observe(ev, session_id)


@pytest.mark.parametrize("harness", ["claude_code", "codex", "antigravity"])
async def test_i1_and_i2_external_live_vs_persisted_within_tolerance(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    tmp_path: Path,
    harness: str,
) -> None:
    t0 = datetime(2026, 12, 4, 5, 0, 0, 250_000, tzinfo=UTC)
    times = _make_turn_times(t0)
    cwd = tmp_path / "work"
    cwd.mkdir()
    record_path = tmp_path / f"{harness}-record.jsonl"
    agent, machine, session_id, inbound_id, input_key, owner, store = await _setup_external_env(
        db_conn, aops_pool, database, record_path, harness=harness, t0=t0
    )

    step_clock = _SteppableClock(t0)
    emitted: list[str] = []
    observer = ExternalDrafts(
        aops_pool,
        owner,
        UserDeliveryMode.NAIVE,
        emitted.append,
        None,
        bus=event_bus,
        clock=step_clock.clock(),
    )
    await _drive_external_live(
        observer,
        step_clock,
        harness=harness,
        session_id=session_id,
        input_key=input_key,
        times=times,
    )
    live_drafts = [live_ev.TimelineDraft.model_validate_json(raw) for raw in emitted]
    snapshot = await read_live_drafts(event_bus, agent)
    assert snapshot is not None
    _assert_i1_live(live_drafts, snapshot, turn_started_at=t0)
    await observer.finish(force=True)

    stream = reader.active_stream(db_conn, agent)
    assert stream is not None
    assert reader.turn_state(db_conn, agent, stream) == (None, None)

    _write_multiblock_record(
        record_path,
        harness=harness,
        session_id=session_id,
        cwd=cwd,
        input_key=input_key,
        times=times,
    )
    with db_conn.transaction():
        _ = db_conn.execute("UPDATE inbound_messages SET status='done' WHERE id=%s", (inbound_id,))
    recovery = RecordRecovery(store, budget=_BUDGET, scan_limit=10, check_interval_s=0.0)
    (prepared,) = await recovery.prepare(owner, machine)
    assert await store.seal(owner, prepared, uuid4(), reduce=_no_wakes)

    persisted_rows = _load_persisted_rows(db_conn, agent)
    _assert_i1_persisted(persisted_rows)
    persisted_content = [r for r in persisted_rows if r[0] in _CONTENT_KINDS]
    tolerance_s = 2.0 if harness == "antigravity" else 1.0
    _assert_i2_parity(snapshot.blocks, persisted_content, tolerance_s=tolerance_s, harness=harness)
