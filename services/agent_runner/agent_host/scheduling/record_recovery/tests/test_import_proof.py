from dataclasses import replace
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
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore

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
