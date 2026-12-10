import json
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from base.clock.tests.manual_timers import ManualTimers
from base.db.tests.identity_rows import create_agent
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.native_process.runtime_incarnation import RuntimeIncarnation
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
    TimelinePending,
    TimelineSeal,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore


async def test_ambiguous_digest_preserves_cut_and_emits_audit_and_stalled_alert(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    loguru_records: LogRecords,
) -> None:
    agent = create_agent(db_conn)
    owner = RuntimeIncarnation(agent, uuid4(), uuid4())
    machine, session = "ambiguous-record-test", "codex-session"
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness,runtime_generation,runtime_owner) "
        "VALUES (%s,'running',%s,'codex',%s,%s) ON CONFLICT (id) DO UPDATE "
        "SET status=EXCLUDED.status,machine=EXCLUDED.machine,harness=EXCLUDED.harness,"
        "runtime_generation=EXCLUDED.runtime_generation,runtime_owner=EXCLUDED.runtime_owner",
        (agent, machine, owner.generation, owner.owner),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,switched_by) "
        "VALUES (%s,0,'codex',%s,'birth')",
        (agent, session),
    )
    db_conn.commit()

    path = tmp_path / "rollout.jsonl"
    first = b'{"ordinal":1}\n'
    repeated = b'{"type":"event_msg","payload":{"type":"item_completed"}}\n'
    original = first + repeated + repeated
    _ = path.write_bytes(original)
    timers = ManualTimers()
    store = RecordStore(aops_pool)
    scanner = RecordRecovery(
        store, budget=ReadBudget(8192, 32), scan_limit=10, check_interval_s=0, timers=timers
    )
    binding = BindingSpec(uuid4(), agent, 0, session, "codex", machine, 0, 1)
    source = SourceRegistration(RECORD, session, path, "rollout", ZERO_CUT, ZERO_CUT, ZERO_CUT)
    assert await store.register(owner, binding, sources=(source,), writer_closed=True)

    projected: list[object] = []

    async def reduce(
        _conn: psycopg.AsyncConnection, _prepared: PreparedSource, rows: tuple[SourceCandidate, ...]
    ) -> tuple[str, ...]:
        projected.extend(row.data for row in rows)
        return ()

    recovery = OwnerRecordRecovery(scanner, reduce, uuid4)
    await recovery.recover(owner, machine)
    _ = path.write_bytes(first + b"\x00\n" + repeated + repeated + b'{"ordinal":2}\n')
    await recovery.recover(owner, machine)
    assert loguru_records.extras(event="record_recovery_stalled") == []
    timers.advance(300)
    await recovery.recover(owner, machine)
    [alert] = loguru_records.extras(event="record_recovery_stalled")
    assert alert["binding_id"] == str(binding.binding_id)
    assert "ambiguous" in str(alert["reason"])
    assert len(projected) == 3
    assert db_conn.execute(
        "SELECT complete_position FROM runtime_source_watermarks WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (len(original),)
    assert db_conn.execute(
        "SELECT event_name,attributes->>'binding_id' FROM audit_events "
        "WHERE agent_id=%s AND event_name LIKE 'record_recovery_%%'",
        (agent,),
    ).fetchall() == [("record_recovery_ambiguous_digest", str(binding.binding_id))]


@pytest.mark.parametrize("between", [33, 34, 65])
async def test_pending_revision_ahead_of_the_cut_does_not_stop_recovery(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, between: int
) -> None:
    agent = create_agent(db_conn)
    owner = RuntimeIncarnation(agent, uuid4(), uuid4())
    machine, session = "pending-revision-test", "antigravity-session"
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness,runtime_generation,runtime_owner) "
        "VALUES (%s,'running',%s,'antigravity',%s,%s) ON CONFLICT (id) DO UPDATE "
        "SET status=EXCLUDED.status,machine=EXCLUDED.machine,harness=EXCLUDED.harness,"
        "runtime_generation=EXCLUDED.runtime_generation,runtime_owner=EXCLUDED.runtime_owner",
        (agent, machine, owner.generation, owner.owner),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,switched_by) "
        "VALUES (%s,0,'antigravity',%s,'birth')",
        (agent, session),
    )
    db_conn.commit()
    path = tmp_path / "transcript_full.jsonl"

    def line(step: int, text: str) -> bytes:
        return (
            json.dumps({"step_index": step, "type": "GENERIC", "content": text}) + "\n"
        ).encode()

    before = line(0, "prelude")
    current = line(1, "current pending")
    later = line(1, "revised pending")
    _ = path.write_bytes(before + current)
    delivered: list[object] = []
    revisions: list[object] = []
    accept = False

    async def project(
        _conn: psycopg.AsyncConnection, _owner: RuntimeIncarnation, prepared: PreparedSource
    ) -> TimelineSeal:
        delivered.extend(row.data["step_index"] for row in prepared.batch.candidates)
        if accept:
            revisions.extend(row.data["content"] for _, row in prepared.timeline_pending)
            return TimelineSeal(pending=())
        return TimelineSeal()

    store = RecordStore(aops_pool, produce_timeline=project)
    scanner = RecordRecovery(store, budget=ReadBudget(8192, 32), scan_limit=10, check_interval_s=0)
    binding = BindingSpec(uuid4(), agent, 0, session, "antigravity", machine, 0, 1)
    assert await store.register(
        owner,
        binding,
        sources=(SourceRegistration(RECORD, session, path, "agy", ZERO_CUT, ZERO_CUT, ZERO_CUT),),
        writer_closed=True,
    )

    async def reduce(
        _conn: psycopg.AsyncConnection,
        _prepared: PreparedSource,
        _rows: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        return ()

    worker = OwnerRecordRecovery(scanner, reduce, uuid4)
    await worker.recover(owner, machine)
    ref = TimelinePending(len(before), len(before + current), sha256(current).hexdigest(), uuid4())
    _ = db_conn.execute(
        "UPDATE runtime_source_watermarks SET pending_refs=%s WHERE binding_id=%s",
        ([ref.ref()], binding.binding_id),
    )
    db_conn.commit()
    fresh = b"".join(line(step, "fresh") for step in range(2, between + 2))
    _ = path.write_bytes(line(0, "longer prelude") + current + fresh + later)
    accept = True
    await worker.recover(owner, machine)
    await worker.recover(owner, machine)
    assert delivered == list(range(between + 2))
    assert revisions == ["revised pending"]
    assert db_conn.execute(
        "SELECT complete_position,pending_refs FROM runtime_source_watermarks WHERE binding_id=%s",
        (binding.binding_id,),
    ).fetchone() == (path.stat().st_size, [])
