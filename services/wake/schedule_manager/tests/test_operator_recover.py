from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from base.agents.incarnation.identity import build_agent_uuid
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import OPERATOR, signed_link
from base.daemon.schedules.occurrence import (
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
)
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    import_owner_schedule,
    install_owner_schedule_schema,
    read_owner_schedule,
)
from base.daemon.schedules.owner_read import (
    ScheduleReadSeed,
    read_local_schedule_rows,
    record_schedule_configuration_error,
    seed_owner_schedule_reads,
)
from base.daemon.schedules.owner_read_store import (
    ScheduleOutcome,
    read_runtime_evidence,
    record_schedule_admission,
    record_schedule_outcome,
)
from base.daemon.schedules.sqlite_store import (
    MachineScheduleScope,
    insert_occurrence,
    install_occurrence_schema,
    read_occurrence,
)
from base.db.sqlite.write import read_transaction, write_transaction
from base.native_process.ownership import LiveReading, OwnedProcess
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL, ProcessControl
from base.native_process.tests.fake_process_control import FakeProcessControl
from base.sessions.posixproc import GroupScan
from services.wake.schedule_manager.operator_recover import (
    ScheduleRecoveryError,
    recover_schedule_occurrences,
)
from services.wake.schedule_manager.run_custody import (
    RunClaim,
    schedule_run_location,
    write_run_claim,
)
from services.wake.schedule_manager.runner import write_single_round_outcome

_NODE = "macbook-air"
_CLUSTER = "metaharness-test"
_AGENT = build_agent_uuid(timestamp_ms=1_700_000_000_010, random_bytes=b"\x07" * 10)
_SLOT = datetime(2026, 12, 14, 17, 40, tzinfo=UTC)
_NOW = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)


class _StubIdentities:
    def __init__(self, *, live_pid: int | None = None) -> None:
        self._live_pid = live_pid

    def read_live(self, identity: OwnedProcess) -> LiveReading | None:
        if self._live_pid is not None and identity.pid == self._live_pid:
            return LiveReading(
                ticks=identity.starttime, pid_exists=True, status="running", identity=identity
            )
        return None

    def signal_pinned(self, identity: OwnedProcess, signum: int) -> bool:
        raise AssertionError(f"unexpected signal_pinned({identity.pid}, {signum})")

    def scan_group(self, pgid: int, *, process_control: ProcessControl) -> GroupScan:
        del pgid, process_control
        return GroupScan(live=1 if self._live_pid is not None else 0, unreadable=0)


def _definition(
    schedule_id: int,
    slot: datetime,
    *,
    trigger_kind: str = "every",
    cron_expr: str | None = None,
    interval_seconds: int | None = 600,
) -> OwnerScheduleDefinition:
    return OwnerScheduleDefinition.model_validate(
        {
            "schedule_id": schedule_id,
            "trigger_kind": trigger_kind,
            "script": "print('ok')\n",
            "timeout_seconds": 60,
            "next_launch_at": slot,
            "enabled": True,
            "run_at": slot if trigger_kind == "at" else None,
            "cron_expr": cron_expr,
            "interval_seconds": interval_seconds,
            "timezone": "UTC",
            "secret_env_vars": (),
        }
    )


def _seed_machine_db(
    db_path: Path,
    definitions: tuple[OwnerScheduleDefinition, ...],
    occurrences: tuple[tuple[OccurrenceRecord, ScheduleOutcome | None], ...],
    *,
    paused: bool = False,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with write_transaction(db_path, darwin=False, timeout_s=2) as conn:
        MachineScheduleScope(_CLUSTER, _NODE, paused=paused).bind(conn)
        install_occurrence_schema(conn)
        install_owner_schedule_schema(conn)
        for defn in definitions:
            import_owner_schedule(conn, defn)
        seeds = tuple(
            ScheduleReadSeed(
                id=defn.schedule_id,
                name=f"sched-{defn.schedule_id}",
                description="test",
                enabled=defn.enabled,
                status="scheduled",
                last_error=None,
                created_at=_SLOT - timedelta(days=1),
                updated_at=_SLOT - timedelta(hours=1),
                created_by_agent_id=None,
                next_launch_at=defn.next_launch_at,
            )
            for defn in definitions
        )
        seed_owner_schedule_reads(
            conn, machine=_NODE, owner_agent_id=None, generation=0, rows=seeds
        )
        for record, runtime_outcome in occurrences:
            insert_occurrence(conn, record)
            record_schedule_admission(conn, record.key, record.owner_generation, admitted_at=_SLOT)
            if runtime_outcome is not None:
                record_schedule_outcome(
                    conn,
                    record.key,
                    record.owner_generation,
                    finished_at=_SLOT + timedelta(seconds=1),
                    outcome=runtime_outcome,
                )


def _seed_agent_db(
    db_path: Path,
    definition: OwnerScheduleDefinition,
    record: OccurrenceRecord,
    *,
    status: str = "active",
    generation: int = 1,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    link = signed_link(
        index=0,
        owner=_NODE,
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=_AGENT,
    )
    with write_transaction(db_path, darwin=False, timeout_s=2) as conn:
        _ = conn.execute(
            "CREATE TABLE placement_link (generation INTEGER PRIMARY KEY, digest TEXT NOT NULL, "
            "owner_node TEXT NOT NULL, payload BLOB NOT NULL, signature BLOB NOT NULL, "
            "evidence_digest TEXT NOT NULL) STRICT"
        )
        _ = conn.execute(
            "CREATE TABLE owner_authority (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
            "cluster_id TEXT NOT NULL, agent TEXT NOT NULL, generation INTEGER, status TEXT) STRICT"
        )
        _ = conn.execute(
            "INSERT INTO placement_link VALUES (?, ?, ?, ?, ?, ?)",
            (0, link.digest(), _NODE, link.signing_bytes(), link.signature, "d"),
        )
        _ = conn.execute(
            "INSERT INTO owner_authority VALUES (1, ?, ?, ?, ?)",
            (_CLUSTER, str(_AGENT), generation, status),
        )
        install_occurrence_schema(conn)
        install_owner_schedule_schema(conn)
        import_owner_schedule(conn, definition)
        seed_owner_schedule_reads(
            conn,
            machine=_NODE,
            owner_agent_id=405,
            generation=generation,
            rows=(
                ScheduleReadSeed(
                    id=definition.schedule_id,
                    name="agent-sched",
                    description=None,
                    enabled=True,
                    status="scheduled",
                    last_error=None,
                    created_at=_SLOT - timedelta(days=1),
                    updated_at=_SLOT,
                    created_by_agent_id=405,
                    next_launch_at=definition.next_launch_at,
                ),
            ),
        )
        insert_occurrence(conn, record)
        record_schedule_admission(conn, record.key, record.owner_generation, admitted_at=_SLOT)
        record_schedule_outcome(
            conn,
            record.key,
            record.owner_generation,
            finished_at=_SLOT + timedelta(seconds=1),
            outcome=ScheduleOutcome.UNKNOWN,
        )


def _write_claim(
    state_dir: Path,
    owner: str | UUID,
    key: OccurrenceKey,
    generation: int,
    *,
    pid: int = 999999,
    starttime: int | None = None,
    with_member: bool = False,
) -> tuple[Path, int]:
    run_dir, run_id = schedule_run_location(state_dir, owner, key, generation)
    run_dir.mkdir(parents=True, exist_ok=True)
    claim = RunClaim(
        schedule_id=int(key.schedule_id),
        run_id=run_id,
        leader=OwnedProcess(pid=pid, birth=1234.0, starttime=starttime),
        pgid=pid,
        deadline=_SLOT + timedelta(minutes=5),
        member=(
            OwnedProcess(pid=pid + 1, birth=1235.0, starttime=starttime) if with_member else None
        ),
    )
    _ = write_run_claim(run_dir, claim)
    return run_dir, run_id


def test_recovers_startup_crash_and_timeout_in_machine_db(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "host.db"
    state_dir = db_path.parent / "schedule-runs"
    def_2 = _definition(
        2, _SLOT, trigger_kind="cron", cron_expr="0 4,7 * * *", interval_seconds=None
    )
    def_52 = _definition(52, _SLOT)
    def_103 = _definition(103, _SLOT, interval_seconds=120)
    rec_2 = OccurrenceRecord(OccurrenceKey("2", _SLOT), OccurrenceState.EXECUTION_UNKNOWN, 0)
    rec_52 = OccurrenceRecord(OccurrenceKey("52", _SLOT), OccurrenceState.EXECUTION_UNKNOWN, 0)
    rec_103 = OccurrenceRecord(OccurrenceKey("103", _SLOT), OccurrenceState.EXECUTION_UNKNOWN, 0)

    _seed_machine_db(
        db_path,
        (def_2, def_52, def_103),
        (
            (rec_2, ScheduleOutcome.UNKNOWN),
            (rec_52, ScheduleOutcome.UNKNOWN),
            (rec_103, ScheduleOutcome.TIMEOUT),
        ),
    )
    _ = _write_claim(state_dir, _NODE, rec_2.key, 0, pid=990001, with_member=False)
    _ = _write_claim(state_dir, _NODE, rec_52.key, 0, pid=990002, with_member=False)
    dir_103, run_103 = _write_claim(state_dir, _NODE, rec_103.key, 0, pid=990003, with_member=True)
    write_single_round_outcome(
        dir_103 / "outcome.json",
        ok=False,
        returncode=124,
        timed_out=True,
        note="timed out after 30s",
        run_id=run_103,
    )

    control = FakeProcessControl(forward_to=SYSTEM_PROCESS_CONTROL)
    for pgid in (990001, 990002, 990003):
        control.refuse(pgid, ProcessLookupError())
    identities = _StubIdentities()

    with pytest.raises(ScheduleRecoveryError, match=r"timed out.*--force-failed"):
        _ = recover_schedule_occurrences(
            db_path,
            now=_NOW,
            process_control=control,
            identity_control=identities,
            darwin=False,
            all_unknown=True,
        )

    preview = recover_schedule_occurrences(
        db_path,
        now=_NOW,
        process_control=control,
        identity_control=identities,
        darwin=False,
        all_unknown=True,
        dry_run=True,
        force_failed=True,
    )
    assert preview.dry_run is True
    assert [item.schedule_id for item in preview.recovered] == [2, 52, 103]
    with read_transaction(db_path, timeout_s=2) as conn:
        assert read_occurrence(conn, rec_2.key) == rec_2

    report = recover_schedule_occurrences(
        db_path,
        now=_NOW,
        process_control=control,
        identity_control=identities,
        darwin=False,
        all_unknown=True,
        force_failed=True,
    )
    assert report.dry_run is False
    assert [(item.schedule_id, item.reason) for item in report.recovered] == [
        (2, "startup_crash_no_member"),
        (52, "startup_crash_no_member"),
        (103, "forced_failed_timed_out"),
    ]
    with read_transaction(db_path, timeout_s=2) as conn:
        for rec in (rec_2, rec_52, rec_103):
            settled = read_occurrence(conn, rec.key)
            assert settled is not None and settled.state is OccurrenceState.COMPLETED
            ev = read_runtime_evidence(conn, rec.key, 0)
            assert ev is not None and ev.outcome is ScheduleOutcome.FAILED
        read_view = read_local_schedule_rows(
            conn, machine=_NODE, owner_agent_id=None, generation=0, paused=False
        )
        for row in read_view.rows:
            assert row.status == "scheduled"
            assert row.last_error is None
            assert row.next_launch_at is not None and row.next_launch_at > _NOW


def test_refuses_when_run_group_is_still_live(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "host.db"
    state_dir = db_path.parent / "schedule-runs"
    defn = _definition(52, _SLOT)
    rec = OccurrenceRecord(OccurrenceKey("52", _SLOT), OccurrenceState.EXECUTION_UNKNOWN, 0)
    _seed_machine_db(db_path, (defn,), ((rec, ScheduleOutcome.UNKNOWN),))
    _ = _write_claim(state_dir, _NODE, rec.key, 0, pid=88888, starttime=42, with_member=False)

    control = FakeProcessControl(groups={88888: 88888}, forward_to=SYSTEM_PROCESS_CONTROL)
    identities = _StubIdentities(live_pid=88888)

    with pytest.raises(ScheduleRecoveryError, match="run group is not empty"):
        _ = recover_schedule_occurrences(
            db_path,
            now=_NOW,
            process_control=control,
            identity_control=identities,
            darwin=False,
            schedule_ids=[52],
            force_failed=True,
        )


def test_classifies_settled_outcome_json_without_force_failed(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "host.db"
    state_dir = db_path.parent / "schedule-runs"
    defn = _definition(7, _SLOT)
    rec = OccurrenceRecord(OccurrenceKey("7", _SLOT), OccurrenceState.EXECUTION_UNKNOWN, 0)
    _seed_machine_db(db_path, (defn,), ((rec, ScheduleOutcome.UNKNOWN),))
    run_dir, run_id = _write_claim(state_dir, _NODE, rec.key, 0, pid=77001, with_member=True)
    write_single_round_outcome(
        run_dir / "outcome.json", ok=True, returncode=0, timed_out=False, note=None, run_id=run_id
    )

    control = FakeProcessControl(forward_to=SYSTEM_PROCESS_CONTROL)
    control.refuse(77001, ProcessLookupError())
    report = recover_schedule_occurrences(
        db_path,
        now=_NOW,
        process_control=control,
        identity_control=_StubIdentities(),
        darwin=False,
        schedule_ids=[7],
    )
    assert len(report.recovered) == 1
    assert report.recovered[0].recorded_outcome == "succeeded"
    assert report.recovered[0].reason == "outcome_succeeded"


def test_clears_stale_configuration_error_when_no_stuck_occurrence(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "host.db"
    defn = _definition(2, _NOW + timedelta(minutes=10))
    _seed_machine_db(db_path, (defn,), ())
    with write_transaction(db_path, darwin=False, timeout_s=2) as conn:
        record_schedule_configuration_error(conn, defn, observed_at=_SLOT)

    report = recover_schedule_occurrences(
        db_path,
        now=_NOW,
        process_control=SYSTEM_PROCESS_CONTROL,
        identity_control=_StubIdentities(),
        darwin=False,
        schedule_ids=[2],
    )
    assert len(report.recovered) == 1
    assert report.recovered[0].reason == "cleared_configuration_error"
    assert report.recovered[0].cleared_configuration_error is True
    with read_transaction(db_path, timeout_s=2) as conn:
        view = read_local_schedule_rows(
            conn, machine=_NODE, owner_agent_id=None, generation=0, paused=False
        )
        assert view.rows[0].status == "scheduled"
        assert view.rows[0].last_error is None


def test_agent_scope_recovery_and_frozen_authority_refusal(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "agents" / str(_AGENT) / "agent.db"
    state_dir = db_path.parent / "schedule-runs"
    defn = _definition(572, _SLOT, trigger_kind="at", interval_seconds=None)
    rec = OccurrenceRecord(OccurrenceKey("572", _SLOT), OccurrenceState.EXECUTION_UNKNOWN, 1)
    _seed_agent_db(db_path, defn, rec, status="frozen", generation=1)
    _ = _write_claim(state_dir, _AGENT, rec.key, 1, pid=66001, with_member=False)

    control = FakeProcessControl(forward_to=SYSTEM_PROCESS_CONTROL)
    control.refuse(66001, ProcessLookupError())

    with pytest.raises(ScheduleRecoveryError, match="requires 'active'"):
        _ = recover_schedule_occurrences(
            db_path,
            now=_NOW,
            process_control=control,
            identity_control=_StubIdentities(),
            darwin=False,
            all_unknown=True,
        )

    with write_transaction(db_path, darwin=False, timeout_s=2) as conn:
        _ = conn.execute("UPDATE owner_authority SET status = 'active'")

    report = recover_schedule_occurrences(
        db_path,
        now=_NOW,
        process_control=control,
        identity_control=_StubIdentities(),
        darwin=False,
        all_unknown=True,
    )
    assert report.scope == "agent"
    assert report.owner == str(_AGENT)
    assert report.recovered[0].advanced_to is None
    with read_transaction(db_path, timeout_s=2) as conn:
        updated = read_owner_schedule(conn, 572)
        assert updated is not None and updated.enabled is False and updated.next_launch_at is None
        view = read_local_schedule_rows(
            conn, machine=_NODE, owner_agent_id=405, generation=1, paused=False
        )
        assert view.rows[0].status == "completed"
        assert view.rows[0].last_error is None
