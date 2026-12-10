from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_record_writer
from agent.runtime.external.harness_inbox import reserve_head_batch
from agent.runtime.external.submission import mark_input_group
from base.agents.context import MeivaContext
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events import reader
from base.agents.runtime_events.boundaries import turn_event
from base.agents.runtime_events.model import TurnAnchor
from base.agents.runtime_events.timing import BlockIdentity, BlockObservation, ObservationLedger
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import RuntimeEventKind
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.tests.identity_rows import create_agent
from base.db.transaction import async_write_transaction
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
)
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime_timeline import (
    active_scope,
    append_batches,
    external_input_pickup_event,
    external_input_turn_id,
    external_timeline_origin,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    PreparedSource,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline

_MACHINE = "company-mini"
_SESSION = "agy-2697"
_OPENING = "opening-input"
_BUDGET = ReadBudget(max_bytes=1024 * 1024, max_rows=64, max_prefix_bytes=1024 * 1024)
_TURN_OPENED = datetime(2026, 12, 8, 3, 27, 10, 970000, tzinfo=UTC)


def _at(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-08T{clock}+00:00")


def _stamp(clock: str) -> str:
    return f"2026-12-08T{clock}Z"


class _Record:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.touch()
        self._pending: list[str] = []
        self._size = 0

    def stage(self, row: dict[str, object]) -> int:
        line = json.dumps(row) + "\n"
        offset = self._size + sum(len(text.encode()) for text in self._pending)
        self._pending.append(line)
        return offset

    def flush(self) -> None:
        with self.path.open("a", encoding="utf-8") as stream:
            for line in self._pending:
                _ = stream.write(line)
        self._size = self.path.stat().st_size
        self._pending.clear()


def _user_input(text: str, created: str, step: int) -> dict[str, object]:
    return {
        "type": "USER_INPUT",
        "status": "DONE",
        "step_index": step,
        "created_at": _stamp(created),
        "content": f"<USER_REQUEST>{text}</USER_REQUEST>",
    }


def _planner(created: str, step: int, *, thinking: str, **extra: object) -> dict[str, object]:
    return {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "step_index": step,
        "created_at": _stamp(created),
        "thinking": thinking,
        **extra,
    }


def _generic(created: str, step: int, content: str) -> dict[str, object]:
    return {
        "type": "GENERIC",
        "status": "DONE",
        "step_index": step,
        "created_at": _stamp(created),
        "content": content,
    }


def _create_agent(conn: psycopg.Connection, harness: Harness = Harness.ANTIGRAVITY) -> int:
    agent = create_agent(conn)
    _ = conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness) VALUES (%s,'idling',%s,%s)",
        (agent, _MACHINE, harness.value),
    )
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,%s,'birth')",
        (agent, harness.value),
    )
    _ = conn.execute(
        "INSERT INTO agent_runtime_streams (agent_id,epoch,context_id,active) "
        "VALUES (%s,0,%s,true)",
        (agent, uuid4()),
    )
    conn.commit()
    return agent


async def _no_effect(
    _conn: psycopg.AsyncConnection,
    _source: PreparedSource,
    _fresh: tuple[SourceCandidate, ...],
) -> tuple[str, ...]:
    return ()


class _Host:
    def __init__(
        self,
        conn: psycopg.Connection,
        pool: AsyncConnectionPool,
        owner: RuntimeIncarnation,
        ledger: ObservationLedger,
    ) -> None:
        self.conn = conn
        self.pool = pool
        self.agent = owner.agent_id
        self.owner = owner
        self.ledger = ledger
        self.ctx = MeivaContext(
            ops_pool=pool, original_incarnation=owner, harness=Harness.ANTIGRAVITY
        )
        self.origin = external_timeline_origin(0, Harness.ANTIGRAVITY.value, _SESSION)
        self.turn = external_input_turn_id(self.origin, 1, _OPENING)
        self.now = _TURN_OPENED

    async def open_turn(self) -> None:
        await _open_turn(self.pool, self.owner, Harness.ANTIGRAVITY, _OPENING, _TURN_OPENED)
        self.ledger.open_turn(
            str(self.turn),
            agent_id=self.agent,
            harness=Harness.ANTIGRAVITY.value,
            now=lambda: self.now,
            started_at=_TURN_OPENED,
        )

    async def pick_up(self, text: str, key: str, at: datetime) -> int:
        row = self.conn.execute(
            "INSERT INTO inbound_messages (agent_id,kind,source,content,created_at) "
            "VALUES (%s,'chat','user',%s,%s) RETURNING id",
            (self.agent, text, at - timedelta(seconds=1)),
        ).fetchone()
        assert row is not None and isinstance(row[0], int)
        self.conn.commit()
        reserved = await reserve_head_batch(self.ctx, self.agent, direct=True)
        assert row[0] in {item.id for item in reserved}
        _ = await mark_input_group(self.ctx, self.agent, [row[0]], key, direct=True)
        await _seal_pickup(self.pool, self.owner, row[0], at)
        self.now = max(self.now, at)
        return row[0]

    def observe(self, kind: str, block: str, started: str, ended: str) -> None:
        identity = BlockIdentity(str(self.turn), kind, str(timeline_id(self.origin, block)))
        _ = self.ledger.observe(identity, BlockObservation(_at(started), _at(ended)), initial=True)
        self.now = max(self.now, _at(ended))


async def _recovery(
    pool: AsyncConnectionPool,
    owner: RuntimeIncarnation,
    record: Path,
    ledger: ObservationLedger | None,
    harness: Harness = Harness.ANTIGRAVITY,
) -> OwnerRecordRecovery:
    store = RecordStore(
        pool,
        produce_timeline=RecordTimeline(UserDeliveryMode.NAIVE, UnreadRows(), ledger),
    )
    binding = BindingSpec(uuid4(), owner.agent_id, 0, _SESSION, harness.value, _MACHINE, 0, 1)
    assert await store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(RECORD, _SESSION, record, "jsonl-v1", ZERO_CUT, ZERO_CUT, ZERO_CUT),
        ),
        writer_closed=True,
    )
    scanner = RecordRecovery(store, budget=_BUDGET, scan_limit=10, check_interval_s=0)
    return OwnerRecordRecovery(scanner, _no_effect, uuid4)


def _ordered_page(conn: psycopg.Connection, agent: int) -> list[reader.EventRow]:
    with conn.transaction():
        stream = reader.active_stream(conn, agent)
        assert stream is not None
        return reader.page(
            conn, agent, stream, first=1, last=stream.last_seq, include_pickup_order=True
        )


async def _answer_q1(host: _Host, record: _Record, *, ledgered: bool) -> tuple[int, int]:
    q1 = await host.pick_up("QA trajectories?", "q1", _at("03:39:52.222"))
    q1_input = record.stage(_user_input("QA trajectories?", "03:39:52", 7495))
    survey = record.stage(
        _planner(
            "03:39:52",
            7496,
            thinking="Look up the QA trajectories.",
            tool_calls=[{"name": "list_dir", "args": {"DirectoryPath": "qa"}}],
        )
    )
    _ = record.stage(_generic("03:40:07", 7497, "six trajectories"))
    host.observe("reasoning", f"agy:{survey}:thinking", "03:39:52.381", "03:40:05.983")
    host.observe("tool_call", f"agy:{survey}:call:0", "03:40:05.983", "03:40:07.100")
    wait = record.stage(
        _planner(
            "03:40:24",
            7501,
            thinking="Check PR CI before answering.",
            tool_calls=[{"name": "schedule", "args": {"DurationSeconds": 180}}],
        )
    )
    if ledgered:
        digest = input_row_digest(_user_input("QA trajectories?", "03:39:52", 7495))
        record_bound_inputs(
            inputs_path(record.path), {q1_input: BoundInput("q1", q1_input, digest)}
        )
    record.flush()
    host.observe("reasoning", f"agy:{wait}:thinking", "03:40:24.700", "03:40:24.784")
    host.observe("tool_call", f"agy:{wait}:call:0", "03:40:24.784", "03:40:36.364")
    return q1, wait


async def _steer_with_q2(
    host: _Host,
    record: _Record,
    recover: Callable[[], Awaitable[object]],
    wait: int,
    *,
    split_scan: bool,
    ledgered: bool,
) -> int:
    q2 = await host.pick_up("demos folder?", "q2", _at("03:41:35.304"))
    _ = record.stage(_generic("03:40:32", 7502, "Tool is running as a background task."))
    answer = record.stage(
        _planner(
            "03:40:36", 7503, thinking="Answer all six QA trajectories.", content="A1: six items"
        )
    )
    host.observe("tool_result", f"agy:{wait}:call:0", "03:40:36.364", "03:41:43.347")
    host.observe("reasoning", f"agy:{answer}:thinking", "03:41:43.347", "03:41:43.394")
    host.observe("reply", f"agy:{answer}", "03:41:43.394", "03:41:43.402")
    if split_scan:
        record.flush()
        _ = await recover()
    q2_input = record.stage(_user_input("demos folder?", "03:41:35", 7504))
    if ledgered:
        digest = input_row_digest(_user_input("demos folder?", "03:41:35", 7504))
        record_bound_inputs(
            inputs_path(record.path), {q2_input: BoundInput("q2", q2_input, digest)}
        )
    demos = record.stage(
        _planner(
            "03:41:43", 7505, thinking="Inventory historical demo PRs.", content="A2: six demo PRs"
        )
    )
    record.flush()
    host.observe("reasoning", f"agy:{demos}:thinking", "03:41:43.402", "03:42:15.197")
    host.observe("reply", f"agy:{demos}", "03:43:49.708", "03:44:39.985")
    return q2


@pytest.mark.parametrize("ledgered", [True, False], ids=["input-ledger", "no-ledger"])
@pytest.mark.parametrize("split_scan", [False, True], ids=["one-seal", "input-sealed-later"])
async def test_agent_2697_late_seal_of_pre_pickup_answer_precedes_the_steering_input(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    split_scan: bool,
    ledgered: bool,
) -> None:
    agent = _create_agent(db_conn)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ledger = ObservationLedger(256)
    host = _Host(db_conn, aops_pool, owner, ledger)
    record = _Record(tmp_path / "transcript_full.jsonl")
    recovery = await _recovery(aops_pool, owner, record.path, ledger)

    def recover() -> Awaitable[object]:
        return recovery.recover(owner, _MACHINE)

    await host.open_turn()
    q1, wait = await _answer_q1(host, record, ledgered=ledgered)
    _ = await recover()
    q2 = await _steer_with_q2(host, record, recover, wait, split_scan=split_scan, ledgered=ledgered)
    _ = await recover()

    rows = [row for row in _ordered_page(db_conn, agent) if row.kind != "turn_opened"]
    provider = [row for row in rows if row.provenance == "provider"]
    assert [(row.kind, row.before_pickup_id) for row in provider] == [
        ("reasoning", None),
        ("tool_call", None),
        ("reasoning", None),
        ("tool_call", None),
        ("tool_result", q2),
        ("reasoning", q2),
        ("reply", q2),
        ("reasoning", None),
        ("reply", None),
    ]
    assert q1 not in {row.before_pickup_id for row in rows}
    pickup_facts = db_conn.execute(
        "SELECT count(*) FROM runtime_source_facts WHERE fact_key LIKE 'timeline-pickup-input:%%'"
    ).fetchone()
    assert pickup_facts == ((2,) if ledgered else (0,))
    _assert_answer_settles_before_q2(rows, provider, q1, q2)


def _assert_answer_settles_before_q2(
    rows: list[reader.EventRow], provider: list[reader.EventRow], q1: int, q2: int
) -> None:
    q1_pickup, q2_pickup = (
        next(row for row in rows if row.kind == "input_ack" and row.fact_ref == inbound)
        for inbound in (q1, q2)
    )
    assert q1_pickup.seq < provider[0].seq < q2_pickup.seq < provider[4].seq
    answer = provider[6]
    assert answer.started_at is not None and q2_pickup.started_at is not None
    assert answer.started_at > q2_pickup.started_at
    displayed = _display_order(rows)
    assert displayed.index(q1_pickup.seq) < displayed.index(provider[0].seq)
    assert displayed.index(answer.seq) < displayed.index(q2_pickup.seq)
    assert displayed.index(q2_pickup.seq) < displayed.index(provider[-1].seq)


class _UnobservedHost(_Host):
    unobserved = False

    def observe(self, kind: str, block: str, started: str, ended: str) -> None:
        if not self.unobserved:
            super().observe(kind, block, started, ended)


@pytest.mark.parametrize("ledgered", [True, False], ids=["input-ledger", "no-ledger"])
@pytest.mark.parametrize("split_scan", [False, True], ids=["one-seal", "input-sealed-later"])
async def test_unobserved_rows_without_a_turn_never_name_a_pickup(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    split_scan: bool,
    ledgered: bool,
) -> None:
    agent = _create_agent(db_conn)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ledger = ObservationLedger(256)
    host = _UnobservedHost(db_conn, aops_pool, owner, ledger)
    record = _Record(tmp_path / "transcript_full.jsonl")
    recovery = await _recovery(aops_pool, owner, record.path, ledger)

    def recover() -> Awaitable[object]:
        return recovery.recover(owner, _MACHINE)

    await host.open_turn()
    _, wait = await _answer_q1(host, record, ledgered=ledgered)
    _ = await recover()
    host.unobserved = True
    _ = await _steer_with_q2(host, record, recover, wait, split_scan=split_scan, ledgered=ledgered)
    _ = await recover()

    provider = [row for row in _ordered_page(db_conn, agent) if row.provenance == "provider"]
    assert split_scan or any(row.turn_id is None for row in provider)
    assert all(row.before_pickup_id is None for row in provider if row.turn_id is None)
    for row in provider:
        _ = row.event(None, kind=RuntimeEventKind(row.kind))
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_source_facts f JOIN agent_runtime_events r "
        "ON r.binding_id=f.binding_id AND r.turn_id IS NULL "
        "AND f.fact_key LIKE 'timeline-before-pickup:' || lpad(r.seq::text,19,'0') || ':%%'"
    ).fetchone() == (0,)


def _display_order(rows: list[reader.EventRow]) -> list[int]:
    by_inbound = {row.fact_ref: row.seq for row in rows if row.kind == "input_ack"}
    moved: dict[int, list[int]] = {}
    kept: list[int] = []
    for row in rows:
        if row.before_pickup_id is not None:
            moved.setdefault(by_inbound[row.before_pickup_id], []).append(row.seq)
        else:
            kept.append(row.seq)
    return [seq for kept_seq in kept for seq in (*moved.get(kept_seq, ()), kept_seq)]


_CLAUDE_RECORDING = (
    Path(__file__).resolve().parents[6]
    / "tests/fixtures/runtime_timeline/recorded/claude_code/record.jsonl"
)


async def _claude_input(
    conn: psycopg.Connection, ctx: MeivaContext, agent: int, key: str, stamp: str
) -> tuple[int, dict[str, object]]:
    opening = cast(dict[str, object], json.loads(_CLAUDE_RECORDING.read_bytes().splitlines()[0]))
    opening.update(uuid=str(key_uuid(key)), sessionId=_SESSION, timestamp=stamp)
    row = conn.execute(
        "INSERT INTO inbound_messages(agent_id,kind,source,content,created_at) "
        "VALUES (%s,'chat','user',%s,%s) RETURNING id",
        (agent, f"input {key}", stamp),
    ).fetchone()
    assert row is not None and isinstance(row[0], int)
    conn.commit()
    reserved = await reserve_head_batch(ctx, agent, direct=True)
    assert row[0] in {item.id for item in reserved}
    _ = await mark_input_group(ctx, agent, [row[0]], key, direct=True)
    return row[0], opening


def _claude_reply(text: str, stamp: str, message_id: str) -> dict[str, object]:
    reply = cast(dict[str, object], json.loads(_CLAUDE_RECORDING.read_bytes().splitlines()[-1]))
    reply.update(uuid=str(uuid4()), sessionId=_SESSION, timestamp=stamp)
    message = cast(dict[str, object], reply["message"])
    message.update(id=message_id, content=[{"type": "text", "text": text}])
    return reply


def _queued(source: dict[str, object], stamp: str) -> dict[str, object]:
    return {
        "type": "attachment",
        "attachment": {"type": "queued_command", "source_uuid": source["uuid"], "prompt": "steer"},
        "timestamp": stamp,
        "uuid": str(uuid4()),
        "sessionId": _SESSION,
        "isSidechain": False,
    }


async def _seal_pickup(
    pool: AsyncConnectionPool, owner: RuntimeIncarnation, inbound: int, at: datetime
) -> None:
    async with async_write_transaction(pool) as conn:
        _ = await lock_runtime_writer(conn, owner)
        scope = await active_scope(conn, owner.agent_id, UserDeliveryMode.NAIVE)
        assert scope is not None
        pickup = external_input_pickup_event(owner.agent_id, scope, inbound, at)
        _ = await append_batches(conn, owner, scope.epoch, scope.context_id, (pickup,), ())


async def _open_turn(
    pool: AsyncConnectionPool, owner: RuntimeIncarnation, harness: Harness, key: str, at: datetime
) -> None:
    origin = external_timeline_origin(0, harness.value, _SESSION)
    turn = external_input_turn_id(origin, 1, key)
    async with async_write_transaction(pool) as conn:
        _ = await lock_runtime_writer(conn, owner)
        scope = await active_scope(conn, owner.agent_id, UserDeliveryMode.NAIVE)
        assert scope is not None
        anchor = TurnAnchor(
            origin=origin,
            process_generation=1,
            input_keys=(key,),
            provider_turn_id=None,
            record_start=None,
        )
        event = turn_event(
            owner.agent_id,
            scope.epoch,
            scope.context_id,
            turn,
            boundary="opened",
            at=at,
            anchor=anchor,
        )
        _ = await append_batches(conn, owner, scope.epoch, scope.context_id, (event,), ())


@pytest.mark.parametrize("split_scan", [False, True], ids=["one-seal", "input-sealed-later"])
async def test_reply_finished_after_pickup_keeps_its_record_place_before_the_queued_steer(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    split_scan: bool,
) -> None:
    agent = _create_agent(db_conn, Harness.CLAUDE_CODE)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=Harness.CLAUDE_CODE)
    path = tmp_path / "claude.jsonl"
    record = _Record(path)
    recovery = await _recovery(aops_pool, owner, path, None, Harness.CLAUDE_CODE)
    first, opening = await _claude_input(db_conn, ctx, agent, "first", "2026-12-05T14:21:04Z")
    steer, steer_opening = await _claude_input(db_conn, ctx, agent, "steer", "2026-12-05T14:21:40Z")
    await _seal_pickup(aops_pool, owner, first, _at_utc("2026-12-05T14:21:04.500"))
    await _open_turn(aops_pool, owner, Harness.CLAUDE_CODE, "first", _at_utc("2026-12-05T14:21:05"))
    await _seal_pickup(aops_pool, owner, steer, _at_utc("2026-12-05T14:21:50"))
    _ = record.stage(opening)
    in_flight = record.stage(_claude_reply("Answer to first", "2026-12-05T14:21:55Z", "msg-a1"))
    if split_scan:
        record.flush()
        await recovery.recover(owner, _MACHINE)
    queued = record.stage(_queued(steer_opening, "2026-12-05T14:22:05Z"))
    after = record.stage(_claude_reply("Answer to steer", "2026-12-05T14:22:08Z", "msg-a2"))
    record.flush()
    await recovery.recover(owner, _MACHINE)

    rows = _ordered_page(db_conn, agent)
    replies = {row.start_pos: row.before_pickup_id for row in rows if row.kind == "reply"}
    assert replies == {in_flight: steer, after: None}
    assert queued < after
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_source_facts WHERE fact_key LIKE 'timeline-pickup-input:%%'"
    ).fetchone() == (2,)


def _at_utc(text: str) -> datetime:
    return datetime.fromisoformat(f"{text}+00:00")
