from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.inbound import RuntimeOwnershipLostError
from base.clock.tests.manual_timers import ManualTimers
from base.db import Database, create_agent
from base.db.protocols import AsyncConnectionLike
from base.deploy.schema.forward_markers import FORWARD_MIGRATIONS
from base.lm.harness.antigravity.timing_store import store_timings, timing_path
from base.lm.harness.antigravity.trajectory import parse_trajectory
from base.lm.harness.codex.transcript.window import EntryParser
from base.lm.harness.registry import SessionRecord
from base.lm.harness.session.transcript.entries import Notice
from base.lm.harness.session.transcript.record_file import FileRow, RecordFile, UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.dispatcher import TurnScheduler
from services.agent_runner.agent_host.scheduling.pending_wakes import scan_rows
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
    SourceCut,
    pin_cut,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    PreparedSource,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    RecordStore,
    StaleSourceError,
)

_MACHINE = "b4-recovery-test"
_SESSION = "01a1cefe-1b10-7702-84c6-59faba75cdf8"
_RETURN_KEY = "notice:msg_01a1cefe-9fbc-7ea0-863f-dfabaa72d75a"
_BUDGET = ReadBudget(max_bytes=128 * 1024, max_rows=256, max_prefix_bytes=128 * 1024)
_FIXTURE = (
    Path(__file__).resolve().parents[5]
    / "base/lm/harness/codex/transcript/tests/fixtures/subagent/rollout.jsonl"
)


@dataclass(frozen=True)
class _ProviderRecord:
    path: Path
    before: SourceCut
    late_reply: bytes

    @property
    def end(self) -> int:
        return self.before.position + len(self.late_reply)

    def append(self, data: bytes) -> None:
        with self.path.open("ab") as file:
            _ = file.write(data)


@pytest.fixture
def provider_record(tmp_path: Path) -> _ProviderRecord:
    *before, reply = _FIXTURE.read_bytes().splitlines(keepends=True)
    assert b"multi_agent.subagent_notification" in reply
    path = tmp_path / "parent.jsonl"
    _ = path.write_bytes(b"".join(before))
    return _ProviderRecord(path, pin_cut(path, path.stat().st_size, budget=_BUDGET), reply)


@pytest.fixture
def intent_db(db_conn: psycopg.Connection) -> Iterator[psycopg.Connection]:
    assert db_conn.info.server_version // 10_000 == 17
    _ = db_conn.execute("CREATE SCHEMA record_recovery_test")
    _ = db_conn.execute(
        "CREATE TABLE record_recovery_test.intents ("
        "binding_id uuid NOT NULL, business_key text NOT NULL, PRIMARY KEY (binding_id, business_key))"
    )
    db_conn.commit()
    try:
        yield db_conn
    finally:
        db_conn.rollback()
        _ = db_conn.execute("DROP TABLE record_recovery_test.intents")
        _ = db_conn.execute("DROP SCHEMA record_recovery_test")
        db_conn.commit()


def _new_owner(
    conn: psycopg.Connection, agent_id: int, *, harness: str = "codex"
) -> RuntimeIncarnation:
    active = RuntimeIncarnation(agent_id, uuid4(), uuid4())
    _ = conn.execute(
        "INSERT INTO agents_meta (id, status, machine, harness, runtime_generation, runtime_owner) "
        "VALUES (%s,'running',%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE SET status='running', "
        "machine=EXCLUDED.machine,harness=EXCLUDED.harness,"
        "runtime_generation=EXCLUDED.runtime_generation,runtime_owner=EXCLUDED.runtime_owner",
        (agent_id, _MACHINE, harness, active.generation, active.owner),
    )
    conn.commit()
    return active


def _binding(
    conn: psycopg.Connection, record: _ProviderRecord
) -> tuple[RuntimeIncarnation, BindingSpec]:
    agent_id = create_agent(conn)
    owner = _new_owner(conn, agent_id)
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id, seq, harness, session_id, source_start, switched_by) "
        "VALUES (%s, 0, 'codex', %s, %s, 'birth')",
        (agent_id, _SESSION, record.before.position),
    )
    conn.commit()
    return owner, BindingSpec(uuid4(), agent_id, 0, _SESSION, "codex", _MACHINE, 0, 1)


async def _register(
    store: RecordStore, owner: RuntimeIncarnation, binding: BindingSpec, record: _ProviderRecord
) -> None:
    initial = SourceRegistration(
        "record", _SESSION, record.path, "rollout-v1", record.before, record.before, record.before
    )
    assert await store.register(owner, binding, sources=(initial,), writer_closed=True)


def _scanner(store: RecordStore) -> RecordRecovery:
    return RecordRecovery(store, budget=_BUDGET, scan_limit=10, check_interval_s=0.0)


def _assert_state(
    conn: psycopg.Connection,
    binding: BindingSpec,
    *,
    position: int,
    seal_id: UUID | None = None,
) -> None:
    row = conn.execute(
        "SELECT complete_position, seal_id FROM runtime_source_watermarks "
        "WHERE binding_id=%s AND source_kind='record'",
        (binding.binding_id,),
    ).fetchone()
    assert row == (position, seal_id)
    facts = conn.execute(
        "SELECT count(*) FROM runtime_source_facts WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone()
    receipt = conn.execute(
        "SELECT seal_id FROM runtime_source_seals WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchall()
    intents = conn.execute(
        "SELECT business_key FROM record_recovery_test.intents WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchall()
    expected = int(seal_id is not None)
    assert facts == (expected,)
    assert receipt == ([(seal_id,)] if seal_id is not None else [])
    assert intents == ([(_RETURN_KEY,)] if seal_id is not None else [])
    conn.commit()


class _PowerCutError(Exception):
    pass


class _LostCommitAcknowledgment:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @asynccontextmanager
    async def connection(
        self, timeout: float | None = None
    ) -> AsyncGenerator[psycopg.AsyncConnection]:
        async with self._pool.connection(timeout=timeout) as conn:
            yield conn
        raise _PowerCutError("durable commit, lost reply")


_CUTS = (
    "provider-write",
    "source-discovery",
    "dispatch",
    "first-read",
    "before-commit",
    "after-commit",
)


@pytest.mark.parametrize("cut", _CUTS)
async def test_cold_scan_recovers_parent_reply_once(
    intent_db: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    provider_record: _ProviderRecord,
    cut: str,
) -> None:
    owner, binding = _binding(intent_db, provider_record)
    store = RecordStore(aops_pool)
    await _register(store, owner, binding, provider_record)
    scanner = _scanner(store)
    provider_record.append(provider_record.late_reply)
    assert intent_db.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (binding.agent_id,)
    ).fetchone() == (0,)
    intent_db.commit()
    prefix = RecordFile(provider_record.path).rows_before(provider_record.before.position).rows
    seal_id = uuid4()
    calls: list[str] = []
    fail = cut == "before-commit"

    async def stage(
        conn: AsyncConnectionLike, prepared: PreparedSource, fresh: tuple[SourceCandidate, ...]
    ) -> tuple[str, ...]:
        parser = EntryParser(UnreadRows(), spawn_prefix=prefix)
        [return_value] = fresh
        assert return_value.main_offset == provider_record.before.position
        row = FileRow(provider_record.before.position, provider_record.end, return_value.data)
        [notice] = parser.entries((row,))
        assert isinstance(notice, Notice)
        assert notice.key == _RETURN_KEY
        assert "BETA" in notice.text
        _ = await conn.execute(
            "INSERT INTO record_recovery_test.intents VALUES (%s,%s)",
            (prepared.binding.binding_id, notice.key),
        )
        calls.append(notice.key)
        if fail:
            raise _PowerCutError("before commit")
        return ()

    prepared = await _cut_recovery(cut, scanner, aops_pool, owner, binding, seal_id, stage)
    committed = cut == "after-commit"
    _assert_state(
        intent_db,
        binding,
        position=provider_record.end if committed else provider_record.before.position,
        seal_id=seal_id if committed else None,
    )

    replacement = _new_owner(intent_db, binding.agent_id)
    fresh_store = RecordStore(aops_pool)
    fresh_scanner = _scanner(fresh_store)
    fail = False
    if committed:
        assert prepared is not None
        assert await fresh_scanner.wake_ids(_MACHINE) == []
        assert await fresh_store.seal(replacement, prepared, seal_id=seal_id, reduce=stage) is False
    else:
        assert await fresh_scanner.wake_ids(_MACHINE) == [binding.agent_id]
        [seen] = await fresh_scanner.prepare(replacement, _MACHINE)
        assert await fresh_store.seal(replacement, seen, seal_id=seal_id, reduce=stage) is True
    _assert_state(intent_db, binding, position=provider_record.end, seal_id=seal_id)
    assert await fresh_scanner.wake_ids(_MACHINE) == []
    assert calls == [_RETURN_KEY] * (2 if cut == "before-commit" else 1)


type _Stage = Callable[
    [AsyncConnectionLike, PreparedSource, tuple[SourceCandidate, ...]], Awaitable[tuple[str, ...]]
]


async def _cut_recovery(
    cut: str,
    scanner: RecordRecovery,
    pool: AsyncConnectionPool,
    owner: RuntimeIncarnation,
    binding: BindingSpec,
    seal_id: UUID,
    stage: _Stage,
) -> PreparedSource | None:
    if cut == "provider-write":
        return None
    wakes = await scan_rows(pool, _MACHINE, recovery=OwnerRecordRecovery(scanner, stage, uuid4))
    assert wakes == [binding.agent_id]
    if cut == "source-discovery":
        return None
    if cut == "dispatch":

        async def would_read(_agent_id: int) -> None:
            pytest.fail("the cut should occur before the scheduled turn runs")

        scheduler = TurnScheduler(would_read, timers=ManualTimers())
        try:
            assert scheduler.wake(binding.agent_id) is not None
            assert scheduler.active_agents == {binding.agent_id}
        finally:
            await scheduler.aclose()
        assert scheduler.active_agents == set()
        return None
    [prepared] = await scanner.prepare(owner, _MACHINE)
    if cut == "first-read":
        return prepared
    if cut == "before-commit":
        store = RecordStore(pool)
        cause = "before commit"
    else:
        store = RecordStore(_LostCommitAcknowledgment(pool))
        cause = "durable commit, lost reply"
    with pytest.raises(_PowerCutError, match=cause):
        _ = await store.seal(owner, prepared, seal_id=seal_id, reduce=stage)
    return prepared


async def _stage_candidate_keys(
    conn: AsyncConnectionLike, prepared: PreparedSource, fresh: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    for candidate in fresh:
        _ = await conn.execute(
            "INSERT INTO record_recovery_test.intents VALUES (%s,%s)",
            (prepared.binding.binding_id, candidate.key),
        )
    return ()


async def test_partial_return_and_revoked_owner_cannot_advance_the_cut(
    intent_db: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    provider_record: _ProviderRecord,
) -> None:
    owner, binding = _binding(intent_db, provider_record)
    store = RecordStore(aops_pool)
    await _register(store, owner, binding, provider_record)
    scanner = _scanner(store)

    provider_record.append(provider_record.late_reply[:-1])
    for partial in await scanner.prepare(owner, _MACHINE):
        assert partial.batch.cut == provider_record.before
        assert partial.batch.candidates == ()
    _assert_state(intent_db, binding, position=provider_record.before.position)

    provider_record.append(provider_record.late_reply[-1:])
    [stale] = await scanner.prepare(owner, _MACHINE)
    replacement = _new_owner(intent_db, binding.agent_id)
    with pytest.raises(RuntimeOwnershipLostError):
        _ = await store.seal(owner, stale, seal_id=uuid4(), reduce=_stage_candidate_keys)
    _assert_state(intent_db, binding, position=provider_record.before.position)

    [fresh] = await _scanner(RecordStore(aops_pool)).prepare(replacement, _MACHINE)
    assert len(fresh.batch.candidates) == 1
    assert await store.seal(replacement, fresh, seal_id=uuid4(), reduce=_stage_candidate_keys)
    assert await scanner.wake_ids(_MACHINE) == []
    assert intent_db.execute(
        "SELECT complete_position, ordinal FROM runtime_source_watermarks WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (provider_record.end, provider_record.before.ordinal + 1)
    intent_db.commit()


def _epoch(
    conn: psycopg.Connection,
    agent_id: int,
    number: int,
    harness: str,
    session: str,
    start: SourceCut,
    *,
    previous_end: SourceCut | None = None,
) -> BindingSpec:
    if previous_end is not None:
        _ = conn.execute(
            "UPDATE agent_harness_epochs SET ended_at=clock_timestamp(), source_end=%s "
            "WHERE agent_id=%s AND seq=%s",
            (previous_end.position, agent_id, number - 1),
        )
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,source_start,switched_by) "
        "VALUES (%s,%s,%s,%s,%s,'user')",
        (agent_id, number, harness, session, start.position),
    )
    conn.commit()
    return BindingSpec(uuid4(), agent_id, number, session, harness, _MACHINE, 0, 1)


@pytest.mark.parametrize("switch_before_close", [True, False], ids=["switch-first", "close-first"])
async def test_epoch_seal_fences_a_close_past_its_source_end(
    intent_db: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    provider_record: _ProviderRecord,
    switch_before_close: bool,
) -> None:
    owner, binding = _binding(intent_db, provider_record)
    store = RecordStore(aops_pool)
    await _register(store, owner, binding, provider_record)
    scanner = _scanner(store)
    provider_record.append(provider_record.late_reply)
    end = pin_cut(provider_record.path, provider_record.end, _BUDGET)
    [prepared] = await scanner.prepare(owner, _MACHINE)
    assert prepared.batch.cut == end

    if not switch_before_close:
        await store.close(owner, binding, ends={"record": end})
        prepared = replace(
            prepared,
            binding=replace(prepared.binding, state="recovering", revision=1),
            watermark=replace(
                prepared.watermark, range_end=end.position, end_anchor_digest=end.anchor_digest
            ),
        )
        assert await scanner.wake_ids(_MACHINE) == []
        assert await scanner.prepare(owner, _MACHINE) == []
        with pytest.raises(StaleSourceError, match="record binding"):
            _ = await store.seal(owner, prepared, seal_id=uuid4(), reduce=_stage_candidate_keys)

    _ = _epoch(
        intent_db,
        binding.agent_id,
        1,
        "claude_code",
        "session-b",
        ZERO_CUT,
        previous_end=provider_record.before,
    )
    assert await scanner.wake_ids(_MACHINE) == []
    assert await scanner.prepare(owner, _MACHINE) == []
    if switch_before_close:
        with pytest.raises(StaleSourceError, match="epoch"):
            await store.close(owner, binding, ends={"record": end})
        await store.close(owner, binding, ends={"record": provider_record.before})
        [bounded] = await scanner.prepare(owner, _MACHINE)
        assert bounded.batch.cut == provider_record.before
        assert bounded.batch.candidates == ()
    with pytest.raises(StaleSourceError, match="record binding"):
        _ = await store.seal(owner, prepared, seal_id=uuid4(), reduce=_stage_candidate_keys)
    _assert_state(intent_db, binding, position=provider_record.before.position)


@pytest.mark.parametrize("gap", [b"", b'{"marker":"unproved-gap"}\n'])
async def test_legacy_cut_and_discontinuous_keys_survive_same_file_return(
    intent_db: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    gap: bytes,
) -> None:
    inherited, settled, unresolved, known, new = (
        b'{"marker":"inherited"}\n',
        b'{"marker":"old-settled"}\n',
        b'{"marker":"unresolved"}\n',
        b'{"marker":"discontinuous-old-settled"}\n',
        b'{"marker":"new-epoch"}\n',
    )
    path = tmp_path / "retained-a.jsonl"
    _ = path.write_bytes(inherited + settled + unresolved + known)
    start = pin_cut(path, len(inherited), budget=_BUDGET)
    legacy = pin_cut(path, len(inherited + settled), budget=_BUDGET)
    handoff = pin_cut(path, len(inherited + settled + unresolved + known), budget=_BUDGET)
    old_known_offset = legacy.position + len(unresolved)
    agent_id = create_agent(intent_db)
    owner = _new_owner(intent_db, agent_id)
    first_a = _epoch(intent_db, agent_id, 0, "codex", _SESSION, start)
    store = RecordStore(aops_pool)
    assert await store.register(
        owner,
        first_a,
        sources=(
            SourceRegistration(
                "record",
                "physical-a",
                path,
                "same-revision",
                start,
                legacy,
                handoff,
                settled_keys=(str(old_known_offset),),
            ),
        ),
        writer_closed=True,
    )
    await store.close(owner, first_a, ends={"record": handoff})

    _ = _epoch(intent_db, agent_id, 1, "claude_code", "session-b", ZERO_CUT, previous_end=handoff)
    with path.open("ab") as file:
        _ = file.write(gap)
    reentry = pin_cut(path, handoff.position + len(gap), budget=_BUDGET)
    last_a = _epoch(intent_db, agent_id, 2, "codex", _SESSION, reentry, previous_end=ZERO_CUT)
    owner = _new_owner(intent_db, agent_id)
    if gap:
        with pytest.raises(StaleSourceError, match="prefix"):
            _ = await store.register(
                owner,
                last_a,
                sources=(
                    SourceRegistration(
                        "record", "physical-a", path, "same-revision", reentry, reentry, reentry
                    ),
                ),
                writer_closed=True,
            )
    assert await store.register(
        owner,
        last_a,
        sources=(
            SourceRegistration(
                "record",
                "physical-a",
                path,
                "same-revision",
                reentry,
                reentry,
                reentry,
                prior_end=pin_cut(path, handoff.position, budget=_BUDGET),
            ),
        ),
        writer_closed=True,
    )
    with path.open("ab") as file:
        _ = file.write(new)
    assert await _scanner(store).wake_ids(_MACHINE) == [agent_id]
    batches = await _scanner(store).prepare(owner, _MACHINE)
    assert {batch.binding.binding_id for batch in batches} == {
        first_a.binding_id,
        last_a.binding_id,
    }
    for batch in batches:
        _ = await store.seal(owner, batch, seal_id=uuid4(), reduce=_stage_candidate_keys)
    assert set(
        intent_db.execute(
            "SELECT binding_id,business_key FROM record_recovery_test.intents"
        ).fetchall()
    ) == {
        (first_a.binding_id, str(legacy.position)),
        (last_a.binding_id, str(reentry.position)),
    }
    assert intent_db.execute(
        "SELECT epoch_start,legacy_settled_cut,handoff_end,range_end,complete_position,settled_keys "
        "FROM runtime_source_watermarks WHERE binding_id=%s",
        (first_a.binding_id,),
    ).fetchone() == (
        start.position,
        legacy.position,
        handoff.position,
        handoff.position,
        handoff.position,
        [str(old_known_offset)],
    )
    intent_db.commit()


def _timing_snapshot(path: Path) -> None:
    snapshot = parse_trajectory(
        {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "numTotalSteps": 1,
            "trajectory": {
                "steps": [
                    {
                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "metadata": {"createdAt": "2026-11-17T05:30:00.123456789Z"},
                        "plannerResponse": {
                            "thinking": "measured thought",
                            "thinkingDuration": "30.265829s",
                        },
                    }
                ]
            },
        }
    )
    store_timings(path, snapshot)


def _timing_sources(
    path: Path, start: SourceCut, settled: SourceCut
) -> tuple[SourceRegistration, ...]:
    return (
        SourceRegistration("record", "antigravity-record", path, "v1", start, settled, settled),
        SourceRegistration(
            "timing", "antigravity-timing", timing_path(path), "v1", ZERO_CUT, ZERO_CUT, ZERO_CUT
        ),
    )


async def test_timing_only_wake_after_return_goes_to_original_binding(
    intent_db: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    main = (
        b'{"type":"PLANNER_RESPONSE","status":"DONE","step_index":0,'
        b'"created_at":"2026-11-17T05:30:00Z","thinking":"measured thought","content":"answer"}\n'
    )
    _ = path.write_bytes(main)
    end = pin_cut(path, len(main), budget=_BUDGET)
    agent_id = create_agent(intent_db)
    first = _epoch(intent_db, agent_id, 0, "antigravity", "session-a", ZERO_CUT)
    owner = _new_owner(intent_db, agent_id, harness="antigravity")
    store = RecordStore(aops_pool)
    scanner = _scanner(store)
    assert await store.register(
        owner, first, sources=_timing_sources(path, ZERO_CUT, end), writer_closed=True
    )
    await store.close(owner, first, ends={"record": end})
    _ = _epoch(intent_db, agent_id, 1, "codex", "session-b", ZERO_CUT, previous_end=end)
    again = _epoch(intent_db, agent_id, 2, "antigravity", "session-a", end, previous_end=ZERO_CUT)
    owner = _new_owner(intent_db, agent_id, harness="antigravity")
    assert await store.register(
        owner, again, sources=_timing_sources(path, end, end), writer_closed=True
    )
    for entry in await scanner.prepare(owner, _MACHINE):
        assert entry.batch.candidates == ()
        _ = await store.seal(owner, entry, seal_id=uuid4(), reduce=_stage_candidate_keys)
    assert await scanner.wake_ids(_MACHINE) == []

    _timing_snapshot(path)
    assert path.read_bytes() == main
    assert await scanner.wake_ids("wrong-machine") == []
    assert await scanner.wake_ids(_MACHINE) == [agent_id]
    batches = await scanner.prepare(owner, _MACHINE)
    key = _one_timing_observation(batches, first)
    for entry in batches:
        _ = await store.seal(owner, entry, seal_id=uuid4(), reduce=_stage_candidate_keys)
    assert await _scanner(RecordStore(aops_pool)).wake_ids(_MACHINE) == []
    assert intent_db.execute(
        "SELECT binding_id,business_key FROM record_recovery_test.intents"
    ).fetchall() == [(first.binding_id, key)]
    intent_db.commit()


def _one_timing_observation(batches: list[PreparedSource], first: BindingSpec) -> str:
    assert {batch.watermark.source_kind for batch in batches} == {"timing"}
    [batch] = [batch for batch in batches if batch.batch.candidates]
    assert batch.binding.binding_id == first.binding_id
    [candidate] = batch.batch.candidates
    assert candidate.main_offset == 0
    assert candidate.data["ms"] == 30265
    return candidate.key


async def test_unproved_legacy_writer_stays_read_only(
    intent_db: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    provider_record: _ProviderRecord,
) -> None:
    owner, binding = _binding(intent_db, provider_record)
    store = RecordStore(aops_pool)
    guessed = SourceRegistration(
        "record",
        _SESSION,
        provider_record.path,
        "rollout-v1",
        provider_record.before,
        provider_record.before,
        provider_record.before,
    )
    scanner = _scanner(store)
    record = SessionRecord(
        binding.agent_id,
        _SESSION,
        str(provider_record.path.parent),
        "codex-test",
        "",
        "",
        "codex",
        1,
    )
    assert await scanner.import_registry(
        owner,
        binding,
        record,
        environ={},
        meiva_home=provider_record.path.parent,
        sources=(guessed,),
        writer_closed=False,
    )
    provider_record.append(provider_record.late_reply)
    assert await _scanner(store).wake_ids(_MACHINE) == []
    assert await _scanner(store).prepare(owner, _MACHINE) == []
    assert intent_db.execute(
        "SELECT state,interest FROM runtime_record_bindings WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == ("compatibility_read_only", False)
    assert intent_db.execute(
        "SELECT count(*) FROM runtime_source_watermarks WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (0,)
    assert provider_record.path.read_bytes().endswith(provider_record.late_reply)
    intent_db.commit()


async def test_launch_intent_survives_before_provider_opens(
    intent_db: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    provider_record: _ProviderRecord,
) -> None:
    owner, binding = _binding(intent_db, provider_record)
    _ = intent_db.execute(
        "UPDATE agent_harness_epochs SET session_id=NULL WHERE agent_id=%s",
        (binding.agent_id,),
    )
    intent_db.commit()
    store = RecordStore(aops_pool)
    assert await store.register(owner, replace(binding, session_id=None), writer_closed=True)
    assert await _scanner(RecordStore(aops_pool)).wake_ids(_MACHINE) == []
    await _register(RecordStore(aops_pool), owner, binding, provider_record)
    provider_record.append(provider_record.late_reply)
    assert await _scanner(RecordStore(aops_pool)).wake_ids(_MACHINE) == [binding.agent_id]
    assert intent_db.execute(
        "SELECT state,session_id FROM runtime_record_bindings WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == ("active", _SESSION)
    intent_db.commit()


async def test_scan_and_registration_tolerate_pre_forward_schema(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    provider_record: _ProviderRecord,
) -> None:
    marker = next(
        item.name for item in FORWARD_MIGRATIONS if item.name.endswith("_runtime-record-bindings")
    )
    _ = db_conn.execute("ALTER TABLE runtime_record_bindings RENAME TO unexpanded_record_bindings")
    _ = db_conn.execute("DELETE FROM schema_migrations WHERE name=%s", (marker,))
    db_conn.commit()
    try:
        owner, binding = _binding(db_conn, provider_record)
        store = RecordStore(aops_pool)
        assert not await store.register(owner, binding, writer_closed=False)
        assert await _scanner(store).wake_ids(_MACHINE) == []
        assert await _scanner(store).prepare(owner, _MACHINE) == []
    finally:
        _ = db_conn.execute(
            "ALTER TABLE unexpanded_record_bindings RENAME TO runtime_record_bindings"
        )
        _ = db_conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (marker,))
        db_conn.commit()


async def test_real_record_seal_appends_parent_timeline_locators(
    intent_db: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    provider_record: _ProviderRecord,
    database: Database,
) -> None:
    from agent.ownership.hosted import admit_hosted_runtime
    from base.api_contracts.user_delivery import UserDeliveryMode
    from base.events.live.projection import TimelineDraft
    from base.lm.harness import TextDelta, TurnOrigin, TurnStarted
    from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
    from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts

    db_conn = intent_db
    _, binding = _binding(db_conn, provider_record)
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agents_meta SET status='idling',runtime_generation=NULL,runtime_owner=NULL "
            "WHERE id=%s",
            (binding.agent_id,),
        )
        _ = db_conn.execute(
            "UPDATE agent_harness_epochs SET source_start=0 WHERE agent_id=%s",
            (binding.agent_id,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) "
            "VALUES (%s,%s,%s,true)",
            (binding.agent_id, binding.epoch, uuid4()),
        )
    db_conn.commit()
    owner = await admit_hosted_runtime(aops_pool, binding.agent_id, _MACHINE, uuid4(), db=database)
    assert owner is not None and owner.write_lease is not None
    store = RecordStore(
        aops_pool, produce_timeline=RecordTimeline(UserDeliveryMode.SDK, UnreadRows())
    )
    initial = SourceRegistration(
        "record", _SESSION, provider_record.path, "rollout-v1", ZERO_CUT, ZERO_CUT, ZERO_CUT
    )
    assert await store.register(owner, binding, sources=(initial,), writer_closed=True)
    (prepared,) = await _scanner(store).prepare(owner, _MACHINE)
    assert await store.seal(owner, prepared, uuid4(), reduce=_stage_candidate_keys)
    rows = db_conn.execute(
        """
        SELECT e.seq,e.kind,e.binding_id,w.complete_position,e.end_pos,e.turn_id,e.block_id
        FROM agent_runtime_events e JOIN runtime_source_watermarks w USING (binding_id)
        WHERE e.agent_id=%s ORDER BY e.seq
        """,
        (binding.agent_id,),
    ).fetchall()
    assert all(row[2] == binding.binding_id and row[4] <= row[3] for row in rows)
    ((_, _, _, _, _, turn_id, block_id),) = [row for row in rows if row[1] == "reply"]
    payloads: list[str] = []
    observer = ExternalDrafts(aops_pool, owner, UserDeliveryMode.SDK, payloads.append, None)
    await observer.observe(
        TurnStarted(
            "turn-1", TurnOrigin.INPUT, (), binding.process_generation, provider_turn_id=_SESSION
        ),
        binding.session_id,
    )
    delta = TextDelta("turn-1", "draft", "msg_02e4f0a0642a8624016af5809a58ec87d0be4696b3e6084ee4")
    await observer.observe(delta, binding.session_id)
    (raw_draft,) = payloads
    draft = TimelineDraft.model_validate_json(raw_draft)
    assert (draft.turn_id, draft.block_id) == (str(turn_id), str(block_id))
