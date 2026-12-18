from __future__ import annotations

import sqlite3
import stat
import sys
import time
from collections.abc import Generator, Iterable
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from base.native_process.umask.tests.unit_umask import under_unit_umask
from services.agent_runner.agent_host.invocation.host_schedules.engine import (
    LOG_FILE,
    HostScheduleEngine,
    ScheduleNotFoundError,
    ScriptLaunch,
    operation_key,
)
from services.agent_runner.agent_host.invocation.host_schedules.plan import (
    RunState,
    ScheduleTrigger,
)
from services.agent_runner.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    install_node_schedule_schema,
    read_schedule,
    recent_runs,
    start_run,
)

_OWNER = UUID("01936f7e-0000-7000-8000-000000000001")
_TARGET = UUID("01936f7e-0000-7000-8000-000000000002")
_T0 = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
_EVERY = ScheduleTrigger(kind="every", timezone="Asia/Shanghai", interval_seconds=60)


@dataclass
class _Databases:
    root: Path
    frozen: set[UUID] = field(default_factory=set)

    def _path(self, agent: UUID | None) -> Path:
        return self.root / ("host.db" if agent is None else f"{agent}.db")

    @contextmanager
    def _open(self, path: Path) -> Generator[sqlite3.Connection]:
        with closing(sqlite3.connect(path, autocommit=True)) as conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            yield conn
            _ = conn.execute("COMMIT")

    def node_transaction(self, *, write: bool) -> AbstractContextManager[sqlite3.Connection]:
        del write
        return self._open(self._path(None))

    def agent_transaction(
        self, agent: UUID, *, write: bool
    ) -> AbstractContextManager[sqlite3.Connection]:
        del write
        if agent in self.frozen:
            raise RuntimeError(f"agent {agent} is frozen for transfer")
        return self._open(self._path(agent))

    def active_agents(self) -> Iterable[UUID]:
        return (_OWNER,)


@dataclass
class _Sink:
    sent: list[tuple[str, UUID, str, str]] = field(default_factory=list)
    refuse: bool = False

    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None:
        if self.refuse:
            raise ValueError("target is not active")
        self.sent.append((str(owner), target, key, content))

    def from_node(self, target: UUID, key: str, content: str) -> None:
        if self.refuse:
            raise ValueError("target is not active")
        self.sent.append(("node", target, key, content))


@dataclass
class _Clock:
    at: datetime = _T0

    def __call__(self) -> datetime:
        return self.at


@dataclass
class _Rig:
    engine: HostScheduleEngine
    databases: _Databases
    sink: _Sink
    clock: _Clock


@pytest.fixture
def rig(tmp_path: Path) -> _Rig:
    databases = _Databases(tmp_path)
    sink = _Sink()
    clock = _Clock()
    release = tmp_path / "release.py"
    _ = release.write_text("print('hello from the release')\n", encoding="utf-8")
    launch = ScriptLaunch(
        interpreter=Path(sys.executable),
        source_root=tmp_path,
        environment={"PATH": "/usr/bin:/bin"},
        work_root=tmp_path / "node-schedules",
        builtins={"hello": release},
    )
    engine = HostScheduleEngine(databases, sink, launch, clock)
    engine.recover()
    return _Rig(engine, databases, sink, clock)


def _message(next_fire_at: datetime | None = _T0, trigger: ScheduleTrigger = _EVERY) -> NewSchedule:
    return NewSchedule(
        name="ping",
        description=None,
        trigger=trigger,
        action="message",
        timeout_seconds=60,
        next_fire_at=next_fire_at,
        created_by=f"agent:{_OWNER}",
        target_agent_uuid=str(_TARGET),
        message="wake up",
    )


def _script(text: str, *, timeout: int = 60) -> NewSchedule:
    return NewSchedule(
        name="job",
        description=None,
        trigger=_EVERY,
        action="script",
        timeout_seconds=timeout,
        next_fire_at=_T0,
        created_by="machine-schedule:mini",
        script_text=text,
    )


def _settle(rig: _Rig, schedule_id: int) -> RunState:
    for _ in range(200):
        _ = rig.engine.tick()
        with rig.databases.node_transaction(write=False) as conn:
            [run] = recent_runs(conn, schedule_id, limit=1)
        if run.state is not RunState.RUNNING:
            return run.state
        time.sleep(0.02)
    raise AssertionError("run did not settle")


def test_an_agent_schedule_fires_once_per_slot_and_catches_up_without_replay(rig: _Rig) -> None:
    row = rig.engine.create(_OWNER, _message())
    _ = rig.engine.tick()
    assert rig.sink.sent == [(str(_OWNER), _TARGET, operation_key(_OWNER, row.id, _T0), "wake up")]

    rig.clock.at = _T0 + timedelta(minutes=10, seconds=5)
    _ = rig.engine.tick()
    _ = rig.engine.tick()

    assert len(rig.sink.sent) == 2
    after = rig.engine.read(_OWNER, row.id)
    assert after.next_fire_at is not None and after.next_fire_at > rig.clock.at
    assert after.last_fired_at == rig.clock.at and after.last_error is None


def test_a_node_schedule_delivers_as_the_node(rig: _Rig) -> None:
    row = rig.engine.create(None, _message())
    _ = rig.engine.tick()
    assert rig.sink.sent == [("node", _TARGET, operation_key(None, row.id, _T0), "wake up")]


def test_a_refused_fire_skips_its_slot_and_is_recorded(rig: _Rig) -> None:
    rig.sink.refuse = True
    row = rig.engine.create(_OWNER, _message())
    _ = rig.engine.tick()
    _ = rig.engine.tick()

    after = rig.engine.read(_OWNER, row.id)
    assert after.last_error == "ValueError: target is not active"
    assert after.enabled and after.next_fire_at is not None and after.next_fire_at > _T0
    assert after.last_fired_at is None


def test_an_at_schedule_stops_after_it_fires(rig: _Rig) -> None:
    at = ScheduleTrigger(kind="at", timezone="UTC", run_at=_T0)
    row = rig.engine.create(_OWNER, _message(trigger=at))
    _ = rig.engine.tick()
    after = rig.engine.read(_OWNER, row.id)
    assert not after.enabled and after.next_fire_at is None
    assert len(rig.sink.sent) == 1


def test_a_frozen_agent_is_held_until_the_next_rescan(rig: _Rig) -> None:
    _ = rig.engine.create(_OWNER, _message(next_fire_at=_T0 + timedelta(seconds=30)))
    rig.databases.frozen.add(_OWNER)
    rig.clock.at = _T0 + timedelta(minutes=1)
    _ = rig.engine.tick()
    assert rig.sink.sent == []
    assert rig.engine.paused(_OWNER) == f"RuntimeError: agent {_OWNER} is frozen for transfer"
    rig.databases.frozen.clear()
    rig.clock.at = _T0 + timedelta(minutes=7)
    _ = rig.engine.tick()
    assert len(rig.sink.sent) == 1
    assert rig.engine.paused(_OWNER) is None


def test_a_script_runs_in_its_directory_and_settles_by_exit_status(rig: _Rig) -> None:
    ok = rig.engine.create(None, _script("print('hello from schedule')"))
    assert _settle(rig, ok.id) is RunState.SUCCEEDED
    log = rig.engine.launch.work_root / str(ok.id) / LOG_FILE
    assert "hello from schedule" in log.read_text()

    bad = rig.engine.create(None, _script("raise SystemExit(3)"))
    assert _settle(rig, bad.id) is RunState.FAILED
    with rig.databases.node_transaction(write=False) as conn:
        [run] = recent_runs(conn, bad.id, limit=1)
    assert run.error == "exit status 3"


def test_a_script_under_a_unit_creates_files_with_the_usual_modes_and_the_host_keeps_its_log_private(
    rig: _Rig,
) -> None:
    with under_unit_umask():
        row = rig.engine.create(None, _script("open('made', 'w').close()"))
        assert _settle(rig, row.id) is RunState.SUCCEEDED
    workdir = rig.engine.launch.work_root / str(row.id)
    assert stat.S_IMODE((workdir / "made").stat().st_mode) == 0o644
    assert stat.S_IMODE((workdir / LOG_FILE).stat().st_mode) == 0o600


def test_a_failed_run_shows_what_its_script_printed(rig: _Rig) -> None:
    script = "print('loading arbiter')\nimport memory_arbiter_from_a_deleted_plugin\n"
    row = rig.engine.create(None, _script(script))
    assert _settle(rig, row.id) is RunState.FAILED

    with rig.databases.node_transaction(write=False) as conn:
        [run] = recent_runs(conn, row.id, limit=1)
    assert run.error is not None and run.error.startswith("exit status 1: ")
    assert "loading arbiter" in run.error
    assert run.error.splitlines()[-1].startswith("ModuleNotFoundError")
    assert rig.engine.read(None, row.id).last_error == run.error


def _builtin(name: str) -> NewSchedule:
    return NewSchedule(
        name=name,
        description=None,
        trigger=_EVERY,
        action="script",
        timeout_seconds=60,
        next_fire_at=_T0,
        created_by="release",
        script_ref=f"builtin:{name}",
    )


def test_a_builtin_runs_the_release_script(rig: _Rig) -> None:
    row = rig.engine.create(None, _builtin("hello"))
    assert _settle(rig, row.id) is RunState.SUCCEEDED
    log = rig.engine.launch.work_root / str(row.id) / LOG_FILE
    assert "hello from the release" in log.read_text()


def test_a_builtin_the_release_does_not_ship_is_refused(rig: _Rig) -> None:
    row = rig.engine.create(None, _builtin("c9-daily-report"))
    _ = rig.engine.tick()
    after = rig.engine.read(None, row.id)
    assert after.last_error is not None and "not in the running release" in after.last_error
    with rig.databases.node_transaction(write=False) as conn:
        assert recent_runs(conn, row.id, limit=1) == ()


def test_a_run_past_its_deadline_is_killed(rig: _Rig) -> None:
    row = rig.engine.create(None, _script("import time; time.sleep(60)", timeout=1))
    _ = rig.engine.tick()
    rig.clock.at = _T0 + timedelta(seconds=2)
    assert _settle(rig, row.id) is RunState.FAILED


def test_a_slot_due_while_the_run_is_running_is_skipped(rig: _Rig) -> None:
    row = rig.engine.create(None, _script("import time; time.sleep(60)", timeout=600))
    _ = rig.engine.tick()
    rig.clock.at = _T0 + timedelta(minutes=1, seconds=1)
    _ = rig.engine.tick()
    after = rig.engine.read(None, row.id)
    assert after.last_error is not None and after.last_error.startswith("overrun")
    rig.engine.stop()
    with rig.databases.node_transaction(write=False) as conn:
        [run] = recent_runs(conn, row.id, limit=1)
    assert run.state is RunState.INTERRUPTED and run.error == "host stopped"


def test_recover_interrupts_a_run_left_by_a_previous_host(rig: _Rig) -> None:
    row = rig.engine.create(None, _script("print('x')"))
    with rig.databases.node_transaction(write=True) as conn:
        install_node_schedule_schema(conn)
        start_run(conn, row.id, _T0, pgid=2**30, now=_T0)
    rig.engine.recover()
    with rig.databases.node_transaction(write=False) as conn:
        [run] = recent_runs(conn, row.id, limit=1)
    assert run.state is RunState.INTERRUPTED and run.error == "host restarted"


def test_stop_start_delete_and_run_now(rig: _Rig) -> None:
    row = rig.engine.create(_OWNER, _message(next_fire_at=_T0 + timedelta(hours=1)))
    stopped = rig.engine.set_enabled(_OWNER, row.id, enabled=False)
    assert not stopped.enabled and stopped.next_fire_at is None
    started = rig.engine.set_enabled(_OWNER, row.id, enabled=True)
    assert started.enabled and started.next_fire_at == _T0 + timedelta(minutes=1)

    _ = rig.engine.run_now(_OWNER, row.id)
    assert rig.sink.sent == [(str(_OWNER), _TARGET, operation_key(_OWNER, row.id, _T0), "wake up")]
    assert rig.engine.read(_OWNER, row.id).next_fire_at == started.next_fire_at

    rig.engine.delete(_OWNER, row.id)
    with pytest.raises(ScheduleNotFoundError):
        _ = rig.engine.read(_OWNER, row.id)
    with rig.databases.agent_transaction(_OWNER, write=False) as conn:
        assert read_schedule(conn, row.id) is None


def test_an_agent_schedule_cannot_run_a_script(rig: _Rig) -> None:
    with pytest.raises(ValueError, match="only delivers a message"):
        _ = rig.engine.create(_OWNER, _script("print('x')"))
