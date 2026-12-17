from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import sysconfig
import venv
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from base.agents.incarnation.identity import build_agent_uuid
from base.daemon.schedules.host_definition import (
    HostScheduleDefinition,
    ScheduleWake,
    import_host_schedule,
    install_host_schedule_schema,
    read_host_schedule,
)
from base.daemon.schedules.host_read import (
    ScheduleReadSeed,
    read_local_schedule_rows,
    seed_host_schedule_reads,
)
from base.daemon.schedules.host_read_store import (
    ScheduleOutcome,
    read_recent_schedule_runs,
)
from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    CustodyGate,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceState,
    OccurrenceStorePort,
    OccurrenceTransition,
    TransitionStoreResult,
)
from base.daemon.schedules.sqlite_store import (
    claim_occurrence,
    install_occurrence_schema,
    read_occurrence,
    transition_occurrence,
)
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.paths import repo_root
from services.agent_runner.agent_host.invocation.host_runtime.sdk.schedules import (
    ScheduleLaunch,
    schedule_launch_environment,
)
from services.wake.schedule_manager.host_local import HostScheduleRunner
from services.wake.schedule_manager.run_custody import (
    RunClaim,
    capture_run_leader,
    schedule_run_location,
    write_run_claim,
)

_AGENT = build_agent_uuid(timestamp_ms=1_700_000_000_000, random_bytes=b"\x01" * 10)
_NEXT_CRON = datetime(2099, 1, 1, 12, 0, tzinfo=UTC)
_NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


class _SqliteHost:
    def __init__(self, db_path: Path, state_dir: Path, generation: int = 0) -> None:
        self._db_path = db_path
        self._state_dir = state_dir
        self._custody = CustodyGate(is_host=True, frozen=False, host_generation=generation)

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

    definition = HostScheduleDefinition(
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
        install_host_schedule_schema(conn)
        install_occurrence_schema(conn)
        import_host_schedule(conn, definition)
        seed_host_schedule_reads(
            conn, machine="mini", host_agent_id=None, generation=0, rows=(seed,)
        )

    sent: list[tuple[str, OccurrenceKey, str]] = []
    runner = HostScheduleRunner[str](
        host=host,
        interpreter=Path(sys.executable),
        launch_env={"MEIVA_HOME": str(tmp_path)},
        now=lambda: _NOW,
        process_control=SYSTEM_PROCESS_CONTROL,
        permit_script=lambda _host, sid, digest: sid == 7 and digest == definition.approval_digest,
        send_wake=lambda host_key, key, wake: sent.append((host_key, key, wake.content)) or True,
    )

    assert runner.run_due("mini", workspace) == ()
    assert sent == []
    _ = runner.run_now("mini", workspace, 7)
    assert len(sent) == 1
    assert sent[0][1] == OccurrenceKey("7", _NOW)
    assert sent[0][2] == "ping"

    with host.schedule_transaction("mini", write=False) as (conn, _):
        after = read_host_schedule(conn, 7)
        assert after is not None and after.next_launch_at == _NEXT_CRON
        read_view = read_local_schedule_rows(
            conn, machine="mini", host_agent_id=None, generation=0, paused=False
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

    definition = HostScheduleDefinition(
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
        install_host_schedule_schema(conn)
        install_occurrence_schema(conn)
        import_host_schedule(conn, definition)
        seed_host_schedule_reads(
            conn, machine="mini", host_agent_id=None, generation=0, rows=(seed,)
        )

    runner = HostScheduleRunner[str](
        host=host,
        interpreter=Path(sys.executable),
        launch_env={"MEIVA_HOME": str(unit_home)},
        now=lambda: now,
        process_control=SYSTEM_PROCESS_CONTROL,
        permit_script=lambda _host, sid, digest: sid == 9 and digest == definition.approval_digest,
    )

    res = runner.run_now("mini", workspace, 9)
    assert res is not None and res.launched
    assert res.settlement is not None and res.settlement.known_completed

    identity = f"mini:9:{OccurrenceKey('9', now).nominal_fire_at_iso}:0"
    run_key = sha256(identity.encode("ascii")).hexdigest()
    log_text = (state_dir / run_key / "latest.log").read_text(encoding="utf-8")
    assert "hello-run-now-log" in log_text

    with host.schedule_transaction("mini", write=False) as (conn, _):
        after = read_host_schedule(conn, 9)
        assert after is not None and after.next_launch_at == _NEXT_CRON
        runs = read_recent_schedule_runs(conn, 9, limit=10)
        assert len(runs) == 1
        assert runs[0].nominal_fire_at == now
        assert runs[0].outcome is ScheduleOutcome.SUCCEEDED


def _every_definition(schedule_id: int, nominal: datetime, script: str) -> HostScheduleDefinition:
    return HostScheduleDefinition(
        schedule_id=schedule_id,
        trigger_kind="every",
        script=script,
        timeout_seconds=60,
        next_launch_at=nominal,
        enabled=True,
        run_at=None,
        cron_expr=None,
        interval_seconds=600,
        timezone="UTC",
        secret_env_vars=(),
    )


def _install(host: _SqliteHost, definition: HostScheduleDefinition, now: datetime) -> None:
    seed = ScheduleReadSeed(
        id=definition.schedule_id,
        name="Script job",
        description=None,
        enabled=True,
        status="scheduled",
        last_error=None,
        created_at=now - timedelta(days=1),
        updated_at=now - timedelta(hours=1),
        created_by_agent_id=None,
        next_launch_at=definition.next_launch_at,
    )
    with host.schedule_transaction("mini", write=True) as (conn, _):
        install_host_schedule_schema(conn)
        install_occurrence_schema(conn)
        import_host_schedule(conn, definition)
        seed_host_schedule_reads(
            conn, machine="mini", host_agent_id=None, generation=0, rows=(seed,)
        )


# meiva:note
# A release venv is built without the project installed (`uv sync --no-install-project`), so its
# interpreter imports only third-party packages. This builds that interpreter: a fresh venv that
# reads this environment's site-packages through a path line, which adds the directory without
# processing its `.pth` files, so the editable install of the checkout is not on `sys.path`.
def _release_like_interpreter(root: Path) -> Path:
    venv.EnvBuilder(with_pip=False, symlinks=True).create(root)
    interpreter = root / "bin" / "python"
    site_packages = subprocess.run(  # noqa: S603
        [str(interpreter), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _ = (Path(site_packages) / "release-deps.pth").write_text(
        sysconfig.get_paths()["purelib"] + "\n", encoding="utf-8"
    )
    return interpreter


def test_due_script_runs_through_the_production_launch_spec_of_a_release_venv(
    tmp_path: Path, unit_home: Path
) -> None:
    interpreter = _release_like_interpreter(tmp_path / "release-venv")
    workspace = tmp_path.resolve() / "workspace"
    workspace.mkdir()
    bare = subprocess.run(  # noqa: S603
        [str(interpreter), "-c", "import services"], cwd=workspace, check=False
    )
    assert bare.returncode != 0, "the release-like interpreter must not import the checkout"

    now = datetime.now(UTC)
    nominal = now - timedelta(seconds=5)
    state_dir = (tmp_path / "schedule-runs").resolve()
    state_dir.mkdir()
    host = _SqliteHost(tmp_path / "node.db", state_dir)
    definition = _every_definition(11, nominal, "print('release-launch-ok')")
    _install(host, definition, now)
    launch = ScheduleLaunch(
        interpreter,
        {"PATH": "/usr/bin:/bin", "HOME": str(unit_home), "MEIVA_HOME": str(unit_home)},
        SYSTEM_PROCESS_CONTROL,
        unit_home,
        os.geteuid(),
        repo_root(),
    )
    runner = HostScheduleRunner[str](
        host=host,
        interpreter=launch.interpreter,
        launch_env=schedule_launch_environment(launch, sdk_socket=None, node="mini"),
        now=lambda: now,
        process_control=SYSTEM_PROCESS_CONTROL,
        permit_script=lambda _host, sid, digest: sid == 11 and digest == definition.approval_digest,
    )

    [dispatched] = runner.run_due("mini", workspace)

    assert dispatched.settlement is not None and dispatched.settlement.known_completed
    run_dir, _ = schedule_run_location(state_dir, "mini", OccurrenceKey("11", nominal), 0)
    assert "release-launch-ok" in (run_dir / "latest.log").read_text(encoding="utf-8")
    with host.schedule_transaction("mini", write=False) as (conn, _):
        [run] = read_recent_schedule_runs(conn, 11, limit=10)
        assert run.outcome is ScheduleOutcome.SUCCEEDED
        after = read_host_schedule(conn, 11)
        assert after is not None and after.next_launch_at is not None
        assert after.next_launch_at > now


@pytest.mark.parametrize("with_claim", [True, False], ids=["dead-group", "no-claim"])
def test_execution_unknown_run_without_a_live_process_settles_failed_and_advances(
    tmp_path: Path, unit_home: Path, with_claim: bool
) -> None:
    now = datetime.now(UTC)
    nominal = now - timedelta(minutes=30)
    state_dir = (tmp_path / "schedule-runs").resolve()
    state_dir.mkdir()
    workspace = tmp_path.resolve() / "workspace"
    workspace.mkdir()
    host = _SqliteHost(tmp_path / "node.db", state_dir)
    definition = _every_definition(52, nominal, "print('never-runs')")
    _install(host, definition, now)
    key = OccurrenceKey("52", nominal)
    with host.schedule_transaction("mini", write=True) as (conn, custody):
        claimed = claim_occurrence(conn, key, custody, admitted_at=nominal)
        assert claimed.record is not None
        _ = transition_occurrence(
            conn,
            claimed.record,
            OccurrenceTransition.MARK_EXECUTION_UNKNOWN,
            custody,
            expected_generation=0,
        )
    if with_claim:
        # The runner leader that died at start (the 2026-12-17 `ModuleNotFoundError`): a claim
        # with no payload member and no outcome file, its process group long gone.
        run_dir, run_id = schedule_run_location(state_dir, "mini", key, 0)
        run_dir.mkdir(mode=0o700)
        leader = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
        )
        try:
            owned = capture_run_leader(leader.pid, process_control=SYSTEM_PROCESS_CONTROL)
            _ = write_run_claim(
                run_dir, RunClaim(52, run_id, owned, owned.pid, now + timedelta(minutes=1))
            )
        finally:
            leader.kill()
            _ = leader.wait()
    runner = HostScheduleRunner[str](
        host=host,
        interpreter=Path(sys.executable),
        launch_env={"MEIVA_HOME": str(unit_home)},
        now=lambda: now,
        process_control=SYSTEM_PROCESS_CONTROL,
        permit_script=lambda _host, sid, digest: sid == 52 and digest == definition.approval_digest,
    )

    assert runner.run_due("mini", workspace) == ()

    with host.schedule_transaction("mini", write=False) as (conn, _):
        settled = read_occurrence(conn, key)
        assert settled is not None and settled.state is OccurrenceState.COMPLETED
        [run] = read_recent_schedule_runs(conn, 52, limit=10)
        assert run.outcome is ScheduleOutcome.FAILED
        after = read_host_schedule(conn, 52)
        assert after is not None and after.next_launch_at is not None
        assert after.next_launch_at > now
