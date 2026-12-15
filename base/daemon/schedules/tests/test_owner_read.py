import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from base.daemon.schedules.occurrence import CustodyGate, OccurrenceKey, OccurrenceTransition
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    advance_owner_schedule,
    import_owner_schedule,
    install_owner_schedule_schema,
    set_owner_schedule_enabled,
)
from base.daemon.schedules.owner_read import (
    ScheduleReadSeed,
    advance_schedule_read,
    read_local_schedule_rows,
    seed_owner_schedule_reads,
    set_schedule_read_enabled,
)
from base.daemon.schedules.owner_read_store import (
    ScheduleError,
    ScheduleOutcome,
    ScheduleReadUnavailableError,
    read_recent_schedule_runs,
    record_schedule_admission,
    record_schedule_outcome,
)
from base.daemon.schedules.sqlite_store import (
    claim_occurrence,
    read_occurrence,
    transition_occurrence,
)

_START = datetime(2026, 12, 13, tzinfo=UTC)


def _definition() -> OwnerScheduleDefinition:
    return OwnerScheduleDefinition(
        schedule_id=11,
        trigger_kind="every",
        script="print('test-script-private')",
        timeout_seconds=15,
        next_launch_at=_START,
        enabled=True,
        run_at=None,
        cron_expr=None,
        interval_seconds=3600,
        timezone="UTC",
        secret_env_vars=("TEST_PRIVATE_NAME",),
    )


def _seed(status: str = "error") -> ScheduleReadSeed:
    return ScheduleReadSeed.model_validate(
        {
            "id": 11,
            "name": "Fixture",
            "description": "Example",
            "enabled": True,
            "status": status,
            "last_error": ScheduleError.IMPORTED,
            "created_at": _START - timedelta(days=1),
            "updated_at": _START - timedelta(hours=1),
            "created_by_agent_id": 5,
            "next_launch_at": _START,
        }
    )


def _read(conn: sqlite3.Connection):
    return read_local_schedule_rows(
        conn,
        machine="mini",
        owner_agent_id=None,
        generation=0,
        paused=True,
    )


def test_authoritative_empty_and_missing_seeds_are_distinct(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "scope.db")) as conn:
        _ = conn.execute("BEGIN")
        with pytest.raises(ScheduleReadUnavailableError, match="coverage"):
            _ = _read(conn)
        seed_owner_schedule_reads(conn, machine="mini", owner_agent_id=None, generation=0, rows=())
        empty = _read(conn)
        assert empty.paused and empty.revision == 1 and empty.rows == ()
        import_owner_schedule(conn, _definition())
        with pytest.raises(ScheduleReadUnavailableError, match="cover"):
            _ = _read(conn)
        with pytest.raises(ScheduleReadUnavailableError, match="cannot be replaced"):
            seed_owner_schedule_reads(
                conn, machine="air", owner_agent_id=None, generation=0, rows=(_seed(),)
            )


def _admit(
    path: Path, definition: OwnerScheduleDefinition, key: OccurrenceKey, authority: CustodyGate
):
    with closing(sqlite3.connect(path)) as conn:
        _ = conn.execute("BEGIN")
        install_owner_schedule_schema(conn)
        import_owner_schedule(conn, definition)
        seed_owner_schedule_reads(
            conn, machine="mini", owner_agent_id=None, generation=0, rows=(_seed(),)
        )
        first = _read(conn)
        assert first.rows[0].last_error is ScheduleError.IMPORTED
        assert first.rows[0].next_launch_at == _START and first.rows[0].enabled
        assert "script" not in first.rows[0].model_dump()
        assert "secret" not in first.rows[0].model_dump_json()
        assert claim_occurrence(conn, key, authority, admitted_at=_START).inserted
        running = _read(conn)
        assert running.revision > first.revision and running.rows[0].status == "running"
        assert running.rows[0].last_error is None
        conn.commit()
        return running


def test_proof_and_witness_advance_in_the_same_owner_transactions(tmp_path: Path) -> None:
    path = tmp_path / "scope.db"
    definition = _definition()
    key = OccurrenceKey("11", _START)
    authority = CustodyGate(is_owner=True, frozen=False, owner_generation=0)
    running = _admit(path, definition, key, authority)
    with closing(sqlite3.connect(path)) as conn:
        _ = conn.execute("BEGIN")
        assert _read(conn) == running
        outcome_at = _START + timedelta(seconds=6)
        record_schedule_outcome(
            conn, key, 0, finished_at=outcome_at, outcome=ScheduleOutcome.FAILED
        )
        claim = read_occurrence(conn, key)
        assert claim is not None
        assert transition_occurrence(
            conn,
            claim,
            OccurrenceTransition.MARK_COMPLETED,
            authority,
            expected_generation=0,
        ).transitioned
        with pytest.raises(ScheduleReadUnavailableError, match="awaiting"):
            _ = _read(conn)
        advanced = advance_owner_schedule(conn, definition, finished_at=outcome_at)
        advance_schedule_read(conn, definition, advanced, key, 0)
        seen = _read(conn)
        assert seen.revision > running.revision
        assert seen.rows[0].last_error is ScheduleError.FAILED
        assert seen.rows[0].status == "error" and seen.rows[0].updated_at == outcome_at
        assert seen.rows[0].next_launch_at == outcome_at + timedelta(hours=1)
        conn.rollback()
        _ = conn.execute("BEGIN")
        assert _read(conn) == running


def test_old_claim_without_admission_time_and_wrong_generation_refuse_read(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "scope.db")) as conn:
        _ = conn.execute("BEGIN")
        install_owner_schedule_schema(conn)
        import_owner_schedule(conn, _definition())
        seed_owner_schedule_reads(
            conn, machine="mini", owner_agent_id=None, generation=0, rows=(_seed(),)
        )
        with pytest.raises(ScheduleReadUnavailableError, match="coverage"):
            _ = read_local_schedule_rows(
                conn, machine="mini", owner_agent_id=None, generation=1, paused=False
            )
        old = claim_occurrence(
            conn,
            OccurrenceKey("11", _START),
            CustodyGate(is_owner=True, frozen=False, owner_generation=0),
        )
        assert old.inserted
        with pytest.raises(ScheduleReadUnavailableError, match="no current run"):
            _ = _read(conn)


def test_toggle_enabled_preserves_approval_digest_and_reads_recent_runs(tmp_path: Path) -> None:
    path = tmp_path / "toggle.db"
    definition = _definition()
    original_approval = definition.approval_digest
    with closing(sqlite3.connect(path)) as conn:
        _ = conn.execute("BEGIN")
        install_owner_schedule_schema(conn)
        import_owner_schedule(conn, definition)
        seed_owner_schedule_reads(
            conn, machine="mini", owner_agent_id=None, generation=0, rows=(_seed(),)
        )
        toggled_at = _START + timedelta(minutes=5)
        disabled = set_owner_schedule_enabled(conn, definition, enabled=False, now=toggled_at)
        assert not disabled.enabled and disabled.next_launch_at is None
        assert disabled.approval_digest == original_approval
        set_schedule_read_enabled(conn, definition, disabled, 0, now=toggled_at)
        stopped_view = _read(conn)
        assert len(stopped_view.rows) == 1
        assert not stopped_view.rows[0].enabled and stopped_view.rows[0].status == "stopped"
        assert stopped_view.rows[0].next_launch_at is None

        reenabled_at = toggled_at + timedelta(minutes=5)
        enabled = set_owner_schedule_enabled(conn, disabled, enabled=True, now=reenabled_at)
        assert enabled.enabled and enabled.next_launch_at == reenabled_at + timedelta(hours=1)
        assert enabled.approval_digest == original_approval
        set_schedule_read_enabled(conn, disabled, enabled, 0, now=reenabled_at)
        scheduled_view = _read(conn)
        assert scheduled_view.rows[0].enabled and scheduled_view.rows[0].status == "scheduled"
        assert scheduled_view.rows[0].last_error is None
        assert scheduled_view.rows[0].next_launch_at == reenabled_at + timedelta(hours=1)

        k1 = OccurrenceKey("11", toggled_at)
        k2 = OccurrenceKey("11", reenabled_at)
        record_schedule_admission(conn, k1, 0, admitted_at=toggled_at)
        record_schedule_outcome(
            conn,
            k1,
            0,
            finished_at=toggled_at + timedelta(seconds=2),
            outcome=ScheduleOutcome.SUCCEEDED,
        )
        record_schedule_admission(conn, k2, 0, admitted_at=reenabled_at)
        runs = read_recent_schedule_runs(conn, 11, limit=10)
        assert [(r.nominal_fire_at, r.outcome) for r in runs] == [
            (reenabled_at, None),
            (toggled_at, ScheduleOutcome.SUCCEEDED),
        ]
        conn.commit()
