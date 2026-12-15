from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from base.agents.incarnation.identity import build_agent_uuid
from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceStorePort,
    OccurrenceTransition,
    TransitionStoreResult,
)
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    ScheduleWake,
    import_owner_schedule,
    install_owner_schedule_schema,
    read_owner_schedule,
)
from base.daemon.schedules.owner_read import (
    ScheduleReadSeed,
    read_local_schedule_rows,
    seed_owner_schedule_reads,
)
from base.daemon.schedules.owner_read_store import (
    ScheduleOutcome,
    read_recent_schedule_runs,
)
from base.daemon.schedules.sqlite_store import (
    claim_occurrence,
    install_occurrence_schema,
    read_occurrence,
    transition_occurrence,
)
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from services.wake.schedule_manager.owner_local import OwnerScheduleRunner

_AGENT = build_agent_uuid(timestamp_ms=1_700_000_000_000, random_bytes=b"\x01" * 10)
_NEXT_CRON = datetime(2099, 1, 1, 12, 0, tzinfo=UTC)
_NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


class _SqliteHost:
    def __init__(self, db_path: Path, state_dir: Path, generation: int = 0) -> None:
        self._db_path = db_path
        self._state_dir = state_dir
        self._custody = CustodyGate(is_owner=True, frozen=False, owner_generation=generation)

    def schedule_state(self, owner: str, /) -> Path:
        del owner
        return self._state_dir

    @contextmanager
    def schedule_transaction(
        self, owner: str, /, *, write: bool
    ) -> Generator[tuple[sqlite3.Connection, CustodyGate]]:
        del owner
        conn = sqlite3.connect(self._db_path)
        try:
            _ = conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn, self._custody
            if write:
                conn.commit()
            else:
                conn.rollback()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def occurrence_store(
        self, owner: str, /, *, settle_while_frozen: bool = False
    ) -> OccurrenceStorePort:
        del owner, settle_while_frozen
        return self

    def start_occurrence[Run](
        self,
        owner: str,
        /,
        key: OccurrenceKey,
        *,
        start: Callable[[OccurrenceRecord], Run],
        admitted_at: datetime | None = None,
    ) -> tuple[ClaimStoreResult, Run | None]:
        with self.schedule_transaction(owner, write=True) as (conn, custody):
            claim = claim_occurrence(conn, key, custody, admitted_at=admitted_at)
        if not claim.inserted or claim.record is None:
            return claim, None
        return claim, start(claim.record)

    def read_occurrence(self, key: OccurrenceKey) -> OccurrenceRecord | None:
        with self.schedule_transaction("mini", write=False) as (conn, _):
            return read_occurrence(conn, key)

    def claim_occurrence(self, key: OccurrenceKey) -> ClaimStoreResult:
        with self.schedule_transaction("mini", write=True) as (conn, custody):
            return claim_occurrence(conn, key, custody)

    def transition_occurrence(
        self, key: OccurrenceKey, transition: OccurrenceTransition, *, expected_generation: int
    ) -> TransitionStoreResult:
        with self.schedule_transaction("mini", write=True) as (conn, custody):
            existing = read_occurrence(conn, key)
            if existing is None:
                raise KeyError(key)
            return transition_occurrence(
                conn, existing, transition, custody, expected_generation=expected_generation
            )


def test_run_now_delivers_wake_and_preserves_cron_cursor(tmp_path: Path) -> None:
    db_path = tmp_path / "node.db"
    state_dir = (tmp_path / "schedule-runs").resolve()
    state_dir.mkdir()
    workspace = tmp_path.resolve() / "workspace"
    workspace.mkdir()
    host = _SqliteHost(db_path, state_dir)

    definition = OwnerScheduleDefinition(
        schedule_id=7,
        trigger_kind="cron",
        script="print('wake')",
        timeout_seconds=30,
        next_launch_at=_NEXT_CRON,
        enabled=True,
        run_at=None,
        cron_expr="0 12 * * *",
        interval_seconds=None,
        timezone="UTC",
        secret_env_vars=(),
        wake=ScheduleWake(agent=_AGENT, content="ping"),
    )
    seed = ScheduleReadSeed(
        id=7,
        name="Daily wake",
        description=None,
        enabled=True,
        status="scheduled",
        last_error=None,
        created_at=_NOW - timedelta(days=1),
        updated_at=_NOW - timedelta(hours=1),
        created_by_agent_id=None,
        next_launch_at=_NEXT_CRON,
    )
    with host.schedule_transaction("mini", write=True) as (conn, _):
        install_owner_schedule_schema(conn)
        install_occurrence_schema(conn)
        import_owner_schedule(conn, definition)
        seed_owner_schedule_reads(
            conn, machine="mini", owner_agent_id=None, generation=0, rows=(seed,)
        )

    sent: list[tuple[str, OccurrenceKey, str]] = []
    runner = OwnerScheduleRunner[str](
        host=host,
        interpreter=Path(sys.executable),
        launch_env={"MEIVA_HOME": str(tmp_path)},
        now=lambda: _NOW,
        process_control=SYSTEM_PROCESS_CONTROL,
        permit_script=lambda _owner, sid, digest: sid == 7 and digest == definition.approval_digest,
        send_wake=lambda owner, key, wake: sent.append((owner, key, wake.content)) or True,
    )

    assert runner.run_due("mini", workspace) == ()
    assert sent == []
    _ = runner.run_now("mini", workspace, 7)
    assert len(sent) == 1
    assert sent[0][1] == OccurrenceKey("7", _NOW)
    assert sent[0][2] == "ping"

    with host.schedule_transaction("mini", write=False) as (conn, _):
        after = read_owner_schedule(conn, 7)
        assert after is not None and after.next_launch_at == _NEXT_CRON
        read_view = read_local_schedule_rows(
            conn, machine="mini", owner_agent_id=None, generation=0, paused=False
        )
        assert read_view.rows[0].next_launch_at == _NEXT_CRON
        assert read_view.rows[0].status == "scheduled"
        runs = read_recent_schedule_runs(conn, 7, limit=10)
        assert len(runs) == 1
        assert runs[0].nominal_fire_at == _NOW
        assert runs[0].outcome is ScheduleOutcome.SUCCEEDED


def test_run_now_executes_script_writes_latest_log_and_preserves_cursor(
    tmp_path: Path, unit_home: Path
) -> None:
    now = datetime.now(UTC)
    db_path = tmp_path / "node.db"
    state_dir = (tmp_path / "schedule-runs").resolve()
    state_dir.mkdir()
    workspace = tmp_path.resolve() / "workspace"
    workspace.mkdir()
    host = _SqliteHost(db_path, state_dir)

    definition = OwnerScheduleDefinition(
        schedule_id=9,
        trigger_kind="every",
        script="print('hello-run-now-log')",
        timeout_seconds=30,
        next_launch_at=_NEXT_CRON,
        enabled=True,
        run_at=None,
        cron_expr=None,
        interval_seconds=3600,
        timezone="UTC",
        secret_env_vars=(),
    )
    seed = ScheduleReadSeed(
        id=9,
        name="Script job",
        description=None,
        enabled=True,
        status="scheduled",
        last_error=None,
        created_at=now - timedelta(days=1),
        updated_at=now - timedelta(hours=1),
        created_by_agent_id=None,
        next_launch_at=_NEXT_CRON,
    )
    with host.schedule_transaction("mini", write=True) as (conn, _):
        install_owner_schedule_schema(conn)
        install_occurrence_schema(conn)
        import_owner_schedule(conn, definition)
        seed_owner_schedule_reads(
            conn, machine="mini", owner_agent_id=None, generation=0, rows=(seed,)
        )

    runner = OwnerScheduleRunner[str](
        host=host,
        interpreter=Path(sys.executable),
        launch_env={"MEIVA_HOME": str(unit_home)},
        now=lambda: now,
        process_control=SYSTEM_PROCESS_CONTROL,
        permit_script=lambda _owner, sid, digest: sid == 9 and digest == definition.approval_digest,
    )

    res = runner.run_now("mini", workspace, 9)
    assert res is not None and res.launched
    assert res.settlement is not None and res.settlement.known_completed

    identity = f"mini:9:{OccurrenceKey('9', now).nominal_fire_at_iso}:0"
    run_key = sha256(identity.encode("ascii")).hexdigest()
    log_text = (state_dir / run_key / "latest.log").read_text(encoding="utf-8")
    assert "hello-run-now-log" in log_text

    with host.schedule_transaction("mini", write=False) as (conn, _):
        after = read_owner_schedule(conn, 9)
        assert after is not None and after.next_launch_at == _NEXT_CRON
        runs = read_recent_schedule_runs(conn, 9, limit=10)
        assert len(runs) == 1
        assert runs[0].nominal_fire_at == now
        assert runs[0].outcome is ScheduleOutcome.SUCCEEDED
