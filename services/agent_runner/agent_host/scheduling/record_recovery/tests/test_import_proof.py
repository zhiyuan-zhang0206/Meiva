from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from base.agents.history.transcript_timeline.record.fork_floor import (
    fork_floor_path,
    write_fork_floor,
)
from base.db.tests.identity_rows import create_agent
from base.lm.harness.antigravity.timing_store import timing_path
from base.lm.harness.antigravity.transcript.input_store import inputs_path
from base.lm.harness.registry import SessionRecord
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCut,
    pin_cut,
)
from services.agent_runner.agent_host.scheduling.record_recovery.import_proof import (
    registry_cuts_match,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    LEDGER,
    RECORD,
    TIMING,
    BindingSpec,
    PreparedSource,
    SourceRegistration,
    TimelineSeal,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    RecordStore,
)
from services.agent_runner.agent_host.scheduling.record_recovery.tests.seal_support import (
    ProduceTimeline,
    prepare_without_read,
)

_BUDGET = ReadBudget(max_bytes=128, max_rows=2, max_prefix_bytes=20)


def test_import_checks_the_handoff_and_previous_range_against_disk(tmp_path: Path) -> None:
    record = tmp_path / "parent.jsonl"
    _ = record.write_bytes(b'{"a":1}\n' * 6)
    prior = pin_cut(record, 16, _BUDGET)
    start = pin_cut(record, 24, _BUDGET)
    handoff = pin_cut(record, 48, _BUDGET)
    source = SourceRegistration(RECORD, "record", record, "revision", start, start, handoff)
    assert registry_cuts_match((replace(source, prior_end=prior),), _BUDGET)
    assert not registry_cuts_match((replace(source, prior_end=replace(prior, ordinal=7)),), _BUDGET)
    assert not registry_cuts_match(
        (replace(source, handoff=SourceCut(47, 6, handoff.anchor_digest)),), _BUDGET
    )
    assert not registry_cuts_match(
        (replace(source, start=replace(start, anchor_digest="0" * 64)),), _BUDGET
    )


def test_only_a_zero_cut_can_prove_an_optional_missing_ledger(tmp_path: Path) -> None:
    record = tmp_path / "parent.jsonl"
    record.touch()
    ledger = tmp_path / "inputs.jsonl"
    primary = SourceRegistration(RECORD, "record", record, "revision", ZERO_CUT, ZERO_CUT, ZERO_CUT)
    sidecar = SourceRegistration(LEDGER, "inputs", ledger, "revision", ZERO_CUT, ZERO_CUT, ZERO_CUT)
    assert registry_cuts_match((primary, sidecar), _BUDGET)
    assert not registry_cuts_match(
        (primary, replace(sidecar, handoff=SourceCut(1, 1, "0" * 64))), _BUDGET
    )
    assert not registry_cuts_match((replace(primary, path=ledger),), _BUDGET)


@pytest.mark.parametrize(
    "proof",
    ["valid", "false-anchor", "missing-sidecar", "below-floor", "no-closure"],
)
async def test_registry_import_requires_disk_and_closed_writer_evidence(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    proof: str,
) -> None:
    native = tmp_path / "native"
    home = tmp_path / "meiva"
    path = native / ".gemini/antigravity-cli/brain/thread/.system_generated/logs/transcript.jsonl"
    path.parent.mkdir(parents=True)
    old = b'{"kind":"inherited"}\n'
    _ = path.write_bytes(old + b'{"kind":"unsettled"}\n')
    floor = pin_cut(path, len(old), _BUDGET)
    end = pin_cut(path, path.stat().st_size, _BUDGET)
    spec, owner = _historical_owner(db_conn, home, floor, end)
    registry = SessionRecord(
        spec.agent_id, "thread", str(tmp_path), "model", "", "", "antigravity", 1
    )
    start = ZERO_CUT if proof == "below-floor" else floor
    handoff = replace(end, anchor_digest="false-anchor") if proof == "false-anchor" else end
    sources = (
        SourceRegistration(RECORD, "parent", path, "v1", start, floor, handoff, end.position),
        SourceRegistration(TIMING, "timing", timing_path(path), "v1", ZERO_CUT, ZERO_CUT, ZERO_CUT),
        SourceRegistration(LEDGER, "input", inputs_path(path), "v1", ZERO_CUT, ZERO_CUT, ZERO_CUT),
    )
    scanner = RecordRecovery(
        RecordStore(aops_pool), budget=_BUDGET, scan_limit=10, check_interval_s=0
    )
    assert await scanner.import_registry(
        owner,
        spec,
        registry,
        environ={"HOME": str(native)},
        meiva_home=home,
        sources=sources[:-1] if proof == "missing-sidecar" else sources,
        writer_closed=True,
        verify_handoff=None if proof == "no-closure" else _verified_historical_cut,
    )
    state = "recovering" if proof == "valid" else "compatibility_read_only"
    assert db_conn.execute(
        "SELECT state FROM runtime_record_bindings WHERE binding_id=%s", (spec.binding_id,)
    ).fetchone() == (state,)
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_source_watermarks WHERE binding_id=%s", (spec.binding_id,)
    ).fetchone() == (3 if proof == "valid" else 0,)


def _historical_owner(
    conn: psycopg.Connection, home: Path, floor: SourceCut, end: SourceCut
) -> tuple[BindingSpec, RuntimeIncarnation]:
    agent_id = create_agent(conn)
    incarnation = RuntimeIncarnation(agent_id, uuid4(), uuid4())
    _ = conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness,runtime_generation,runtime_owner) "
        "VALUES (%s,'running','source-machine','codex',%s,%s)",
        (agent_id, incarnation.generation, incarnation.owner),
    )
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs "
        "(agent_id,seq,harness,session_id,switched_by,started_at,ended_at,source_start,source_end) "
        "VALUES (%s,0,'antigravity','thread','birth',statement_timestamp(),statement_timestamp(),%s,%s),"
        "(%s,1,'codex',NULL,'self',statement_timestamp(),NULL,NULL,NULL)",
        (agent_id, floor.position, end.position, agent_id),
    )
    conn.commit()
    ref = fork_floor_path(home, agent_id, "antigravity")
    write_fork_floor(ref, session_id="thread", floor=floor.position)
    return (
        BindingSpec(
            uuid4(), agent_id, 0, "thread", "antigravity", "source-machine", 0, 1, str(ref)
        ),
        incarnation,
    )


async def _verified_historical_cut(
    conn: psycopg.AsyncConnection,
    spec: BindingSpec,
    sources: tuple[SourceRegistration, ...],
) -> bool:
    main = next(source for source in sources if source.kind == RECORD)
    cut = await (
        await conn.execute(
            "SELECT source_start, source_end FROM agent_harness_epochs "
            "WHERE agent_id=%s AND seq=%s AND ended_at IS NOT NULL AND session_id=%s",
            (spec.agent_id, spec.epoch, spec.session_id),
        )
    ).fetchone()
    return cut == (main.settled.position, main.handoff.position)


async def _active_recovery(
    db_conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    path: Path,
    harness: str,
    project: ProduceTimeline,
    *,
    floor: SourceCut = ZERO_CUT,
) -> tuple[RuntimeIncarnation, BindingSpec, OwnerRecordRecovery]:
    agent = create_agent(db_conn)
    owner = RuntimeIncarnation(agent, uuid4(), uuid4())
    machine, session = "coordinate-repair-test", "coordinate-session"
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness,runtime_generation,runtime_owner) "
        "VALUES (%s,'running',%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE "
        "SET status=EXCLUDED.status,machine=EXCLUDED.machine,harness=EXCLUDED.harness,"
        "runtime_generation=EXCLUDED.runtime_generation,runtime_owner=EXCLUDED.runtime_owner",
        (agent, machine, harness, owner.generation, owner.owner),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,switched_by,source_start) "
        "VALUES (%s,0,%s,%s,'birth',%s)",
        (agent, harness, session, floor.position),
    )
    db_conn.commit()
    store = RecordStore(pool, produce_timeline=prepare_without_read(project))
    binding = BindingSpec(uuid4(), agent, 0, session, harness, machine, 0, 1)
    cut = SourceRegistration(RECORD, session, path, "jsonl", floor, floor, floor)
    assert await store.register(owner, binding, sources=(cut,), writer_closed=True)
    scanner = RecordRecovery(store, budget=ReadBudget(8192, 32), scan_limit=10, check_interval_s=0)
    return owner, binding, OwnerRecordRecovery(scanner, _no_effect, uuid4)


async def _no_effect(
    _conn: psycopg.AsyncConnection, _source: PreparedSource, _facts: object
) -> tuple[str, ...]:
    return ()


async def test_antigravity_reanchors_a_shifted_nonzero_epoch_floor(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    previous = b'{"step_index":2141,"type":"PLANNER_RESPONSE","content":"previous epoch"}\n'
    first = b'{"step_index":2142,"type":"USER_INPUT","content":"owned request"}\n'
    second = b'{"step_index":2143,"type":"SYSTEM_MESSAGE","content":"owned system row"}\n'
    fresh = b'{"step_index":2204,"type":"USER_INPUT","content":"new request"}\n'
    reply = b'{"step_index":2205,"type":"PLANNER_RESPONSE","content":"new reply"}\n'
    _ = path.write_bytes(previous + first + second)
    floor = pin_cut(path, len(previous), ReadBudget(8192, 32))
    delivered: list[object] = []

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, source: PreparedSource
    ) -> TimelineSeal:
        delivered.extend(row.data["step_index"] for row in source.batch.candidates)
        return TimelineSeal()

    owner, binding, worker = await _active_recovery(
        db_conn, aops_pool, path, "antigravity", project, floor=floor
    )
    await worker.recover(owner, binding.machine)
    assert delivered == [2142, 2143]
    _ = db_conn.execute(
        "UPDATE runtime_source_facts SET fact_key=source_offset::text "
        "WHERE binding_id=%s AND source_kind='record' AND starts_with(fact_key, 'record-id:')",
        (binding.binding_id,),
    )
    db_conn.commit()

    rewritten = previous.replace(b"previous epoch", b"previous epoch expanded")
    assert len(rewritten) == len(previous) + 9
    _ = path.write_bytes(rewritten + first + second + fresh + reply)
    await worker.recover(owner, binding.machine)
    await worker.recover(owner, binding.machine)
    assert delivered == [2142, 2143, 2204, 2205]
    new_floor = pin_cut(path, len(rewritten), ReadBudget(8192, 32))
    assert db_conn.execute(
        "SELECT epoch_start,legacy_settled_cut,handoff_end,start_anchor_digest,"
        "handoff_anchor_digest,complete_position FROM runtime_source_watermarks "
        "WHERE binding_id=%s AND source_kind='record'",
        (binding.binding_id,),
    ).fetchone() == (
        len(rewritten),
        len(rewritten),
        len(rewritten),
        new_floor.anchor_digest,
        new_floor.anchor_digest,
        path.stat().st_size,
    )
    assert db_conn.execute(
        "SELECT retired_record_witness FROM runtime_source_facts "
        "WHERE binding_id=%s AND source_kind='record' AND fact_key=%s",
        (binding.binding_id, str(len(previous))),
    ).fetchone() == (True,)
    assert db_conn.execute(
        "SELECT count(*) FROM audit_events WHERE agent_id=%s AND event_name='record_recovery_reanchored'",
        (owner.agent_id,),
    ).fetchone() == (1,)


@pytest.mark.parametrize("full_replay", [False, True], ids=["first-pair", "whole-sealed-range"])
async def test_replayed_floor_rows_do_not_admit_an_earlier_epoch_row(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, full_replay: bool
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    previous = b'{"step_index":9,"type":"PLANNER_RESPONSE","content":"old prefix"}\n'
    first = b'{"step_index":10,"type":"USER_INPUT","content":"opening"}\n'
    second = b'{"step_index":11,"type":"SYSTEM_MESSAGE","content":"context"}\n'
    third = b'{"step_index":12,"type":"PLANNER_RESPONSE","content":"settled reply"}\n'
    outsider = b'{"step_index":8,"type":"PLANNER_RESPONSE","content":"old epoch reply"}\n'
    fresh = b'{"step_index":13,"type":"PLANNER_RESPONSE","content":"new reply"}\n'
    _ = path.write_bytes(previous + first + second + third)
    floor = pin_cut(path, len(previous), _BUDGET)
    saved = pin_cut(path, path.stat().st_size, _BUDGET)
    delivered: list[object] = []

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, source: PreparedSource
    ) -> TimelineSeal:
        delivered.extend(row.data["step_index"] for row in source.batch.candidates)
        return TimelineSeal()

    owner, binding, worker = await _active_recovery(
        db_conn, aops_pool, path, "antigravity", project, floor=floor
    )
    await worker.recover(owner, binding.machine)
    expanded = previous.replace(b"old prefix", b"old prefix expanded")
    sealed = first + second + third
    replay = sealed if full_replay else first + second
    _ = path.write_bytes(expanded + replay + outsider + sealed + fresh)
    await worker.recover(owner, binding.machine)
    await worker.recover(owner, binding.machine)

    assert delivered == [10, 11, 12]
    assert db_conn.execute(
        "SELECT epoch_start,complete_position,anchor_digest FROM runtime_source_watermarks "
        "WHERE binding_id=%s AND source_kind='record'",
        (binding.binding_id,),
    ).fetchone() == (floor.position, saved.position, saved.anchor_digest)
    assert db_conn.execute(
        "SELECT event_name FROM audit_events WHERE agent_id=%s "
        "AND event_name IN ('record_recovery_ambiguous_digest','record_recovery_reanchored')",
        (owner.agent_id,),
    ).fetchall() == [("record_recovery_ambiguous_digest",)]


async def test_moved_floor_requires_the_sealed_revision_even_with_a_stale_witness(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    older = b'{"step_index":8,"type":"PLANNER_RESPONSE","content":"earlier epoch"}\n'
    prefix = older + b'{"step_index":9,"type":"PLANNER_RESPONSE","content":"old prefix"}\n'
    opening = b'{"step_index":10,"type":"USER_INPUT"}\n{"step_index":11,"type":"SYSTEM_MESSAGE"}\n'
    stale = b'{"step_index":12,"type":"PLANNER_RESPONSE","content":"old"}\n'
    current = stale.replace(b'"old"', b'"new"')
    fresh = b'{"step_index":13,"type":"PLANNER_RESPONSE","content":"new reply"}\n'
    _ = path.write_bytes(prefix + opening + stale)
    floor = pin_cut(path, len(prefix), _BUDGET)
    delivered: list[object] = []

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, source: PreparedSource
    ) -> TimelineSeal:
        delivered.extend(row.data["step_index"] for row in source.batch.candidates)
        return TimelineSeal()

    owner, binding, worker = await _active_recovery(
        db_conn, aops_pool, path, "antigravity", project, floor=floor
    )
    await worker.recover(owner, binding.machine)
    _ = path.write_bytes(prefix + opening + current)
    await worker.recover(owner, binding.machine)
    saved = pin_cut(path, path.stat().st_size, _BUDGET)
    witnesses = db_conn.execute(
        "SELECT content_digest FROM runtime_source_facts WHERE binding_id=%s "
        "AND source_kind='record' AND source_offset=%s AND NOT retired_record_witness",
        (binding.binding_id, len(prefix + opening)),
    ).fetchall()
    assert {item[0] for item in witnesses} == {
        sha256(stale).hexdigest(),
        sha256(current).hexdigest(),
    }
    db_conn.commit()

    expanded = prefix.replace(b"old prefix", b"old prefix expanded")
    _ = path.write_bytes(expanded + opening + stale + older + fresh)
    await worker.recover(owner, binding.machine)
    assert delivered == [10, 11, 12]
    assert db_conn.execute(
        "SELECT epoch_start,complete_position,ordinal,anchor_digest FROM runtime_source_watermarks "
        "WHERE binding_id=%s AND source_kind='record'",
        (binding.binding_id,),
    ).fetchone() == (floor.position, saved.position, saved.ordinal, saved.anchor_digest)
    db_conn.commit()

    _ = path.write_bytes(expanded + opening + current + fresh)
    await worker.recover(owner, binding.machine)
    assert delivered == [10, 11, 12, 13]
