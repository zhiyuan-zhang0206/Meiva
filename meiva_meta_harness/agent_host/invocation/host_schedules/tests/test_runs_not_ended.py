"""A script run that does not end when it is stopped, and a scope whose runs cannot be looked through.

The process is real. Only the signals to it are withheld, as from one that hangs in the kernel."""

from __future__ import annotations

import asyncio
import subprocess
import time
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import psutil
import pytest

from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva_meta_harness.agent_host.invocation.host_schedules.engine import (
    AGENT_WORK_DIRECTORY,
    RunsNotEndedError,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import (
    RETRY_WINDOW,
    RunState,
    ScheduleTrigger,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.run_files import (
    CLAIM_FILE,
    write_claim,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    RunRow,
    start_run,
)

from .engine_rig import OWNER, T0, Rig, make_rig

_EVERY = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=300)
_SLOT = timedelta(minutes=5)
_HANGS = "import time; time.sleep(60)"


@dataclass
class _Withheld:
    """Real process control whose signals do not arrive while `on` is set."""

    on: bool = True

    def kill(self, pid: int, signum: int, /) -> None:
        if not self.on or signum == 0:
            SYSTEM_PROCESS_CONTROL.kill(pid, signum)

    def killpg(self, pgid: int, signum: int, /) -> None:
        if not self.on or signum == 0:
            SYSTEM_PROCESS_CONTROL.killpg(pgid, signum)

    def getpgid(self, pid: int, /) -> int:
        return SYSTEM_PROCESS_CONTROL.getpgid(pid)

    def getsid(self, pid: int, /) -> int:
        return SYSTEM_PROCESS_CONTROL.getsid(pid)


class _Fast:
    """The real clock, ten times as fast: the wait for a killed process is half a second."""

    def monotonic(self) -> float:
        return time.monotonic() * 10

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds / 10)

    async def asleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds / 10)


@dataclass
class _Home:
    path: Path
    control: _Withheld = field(default_factory=_Withheld)

    def host(self) -> Rig:
        """A Host that starts here, as after the one before it was killed."""
        return make_rig(self.path, timers=_Fast(), control=self.control)

    def directory(self, scope: UUID | None, schedule_id: int) -> Path:
        root = (
            self.path / "node-schedules"
            if scope is None
            else self.path / "workspaces" / str(scope) / AGENT_WORK_DIRECTORY
        )
        return root / str(schedule_id)

    def claimed(self, scope: UUID | None, schedule_id: int) -> bool:
        return (self.directory(scope, schedule_id) / CLAIM_FILE).exists()


@pytest.fixture
def home(tmp_path: Path) -> Generator[_Home]:
    home = _Home(tmp_path)
    yield home
    home.control.on = False
    for child in psutil.Process().children():
        child.kill()


def _script(text: str, *, trigger: ScheduleTrigger = _EVERY, timeout: int = 60) -> NewSchedule:
    return NewSchedule(
        name="report",
        description=None,
        trigger=trigger,
        action="script",
        timeout_seconds=timeout,
        next_fire_at=T0,
        created_by=f"agent:{OWNER}",
        script_text=text,
    )


def _runs(rig: Rig, scope: UUID | None, schedule_id: int) -> tuple[RunRow, ...]:
    return rig.engine.runs(scope, schedule_id, limit=9)


def _ticked(rig: Rig, seconds: float = 0) -> None:
    rig.clock.at += timedelta(seconds=seconds)
    _ = rig.engine.tick()


def _settled(rig: Rig, scope: UUID | None, schedule_id: int) -> RunRow:
    """The latest run once it is over."""
    for _ in range(500):
        _ticked(rig)
        latest = _runs(rig, scope, schedule_id)[0]
        if latest.state is not RunState.RUNNING:
            return latest
        time.sleep(0.01)
    raise AssertionError("the run goes on")


def _assert_held(rig: Rig, scope: UUID | None, schedule_id: int, pid: int) -> None:
    trouble = rig.engine.trouble()
    assert trouble is not None and f"process {pid} of schedule {schedule_id} of" in trouble
    assert psutil.pid_exists(pid)


@pytest.mark.parametrize("scope", [None, OWNER])
def test_a_run_a_restarted_host_cannot_end_keeps_its_claim_and_its_schedule_waiting(
    home: _Home, scope: UUID | None
) -> None:
    before = home.host()
    row = before.engine.create(scope, _script(_HANGS))
    _ticked(before)
    [run] = _runs(before, scope, row.id)

    # This Host is gone; the script it started is not.
    rig = home.host()
    other = rig.engine.create(scope, _script("print('fine')"))
    rig.clock.at = T0 + _SLOT
    _ticked(rig)
    _assert_held(rig, scope, row.id, run.pgid)
    assert _runs(rig, scope, row.id) == (run,) and home.claimed(scope, row.id)
    assert "overrun" in (rig.engine.read(scope, row.id).last_error or "")
    with pytest.raises(ValueError, match="already running"):
        _ = rig.engine.run_now(scope, row.id)
    assert _settled(rig, scope, other.id).state is RunState.SUCCEEDED

    # The next Host finds it too, and it is stopped as soon as a signal arrives.
    again = home.host()
    again.clock.at = rig.clock.at
    _assert_held(again, scope, row.id, run.pgid)
    home.control.on = False
    ended = _settled(again, scope, row.id)
    assert (ended.state, ended.error) == (RunState.INTERRUPTED, "host restarted")
    assert not home.claimed(scope, row.id) and again.engine.trouble() is None

    _ticked(again, _SLOT.total_seconds())
    assert len(_runs(again, scope, row.id)) == 2
    again.engine.stop()


def test_a_claimed_process_without_a_run_record_is_waited_for_too(home: _Home) -> None:
    rig = home.host()
    row = rig.engine.create(None, _script("print('fine')"))
    process = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    directory = home.directory(None, row.id)
    directory.mkdir(parents=True)
    write_claim(directory, "mini", OwnedProcess.capture(psutil.Process(process.pid)))

    rig = home.host()
    _ticked(rig)
    _assert_held(rig, None, row.id, process.pid)
    assert _runs(rig, None, row.id) == () and home.claimed(None, row.id)

    home.control.on = False
    _ticked(rig)
    assert process.wait(timeout=10) != 0
    _ticked(rig)
    assert rig.engine.trouble() is None and not home.claimed(None, row.id)


def test_a_run_past_its_time_that_does_not_end_holds_its_schedule(home: _Home) -> None:
    rig = home.host()
    row = rig.engine.create(OWNER, _script(_HANGS, timeout=60))
    _ticked(rig)
    [run] = _runs(rig, OWNER, row.id)
    _ticked(rig, 61)
    _assert_held(rig, OWNER, row.id, run.pgid)
    _ticked(rig, _SLOT.total_seconds())
    assert _runs(rig, OWNER, row.id) == (run,)

    # A Host that stops leaves it to the next one.
    rig.engine.stop()
    assert _runs(rig, OWNER, row.id) == (run,) and home.claimed(OWNER, row.id)

    home.control.on = False
    ended = _settled(rig, OWNER, row.id)
    assert ended.state is RunState.FAILED and (ended.error or "").startswith("timed out")
    [notice] = rig.sink.sent
    assert "timed out" in notice[3]


def test_a_script_that_could_not_be_registered_and_does_not_end_holds_its_schedule(
    home: _Home,
) -> None:
    def refuse(_pid: int, _run: object) -> None:
        raise OSError("not registered")

    rig = home.host()
    rig.engine.register_process = refuse
    row = rig.engine.create(OWNER, _script(_HANGS))
    _ticked(rig)
    [run] = _runs(rig, OWNER, row.id)
    _assert_held(rig, OWNER, row.id, run.pgid)
    _ticked(rig, _SLOT.total_seconds())
    assert _runs(rig, OWNER, row.id) == (run,)

    home.control.on = False
    ended = _settled(rig, OWNER, row.id)
    assert ended.state is RunState.FAILED and "not registered" in (ended.error or "")


def test_an_agent_whose_script_does_not_end_stays(home: _Home) -> None:
    """On another Host its schedule would start a second run beside this one."""
    rig = home.host()
    row = rig.engine.create(OWNER, _script(_HANGS))
    _ticked(rig)
    [run] = _runs(rig, OWNER, row.id)
    with pytest.raises(RunsNotEndedError, match=f"process {run.pgid} of schedule {row.id}"):
        rig.engine.release(OWNER)
    assert home.claimed(OWNER, row.id)

    home.control.on = False
    rig.engine.release(OWNER)
    [ended] = _runs(rig, OWNER, row.id)
    assert ended.state is RunState.INTERRUPTED and not home.claimed(OWNER, row.id)


def test_a_one_shot_script_waits_for_the_recovery_however_late_it_is(home: _Home) -> None:
    before = home.host()
    once = ScheduleTrigger(kind="at", timezone="UTC", run_at=T0)
    row = before.engine.create(None, _script("print('fine')", trigger=once))

    def rename(name: str, to: str) -> None:
        with before.databases.host_transaction(write=True) as conn:
            _ = conn.execute(f"ALTER TABLE {name} RENAME TO {to}")

    rename("schedule_runs", "schedule_runs_away")
    rig = home.host()
    rig.clock.at = T0 + 2 * RETRY_WINDOW
    for _ in range(3):
        _ticked(rig, 1800)
        waiting = rig.engine.read(None, row.id)
        assert waiting.enabled and "schedule_runs" in (waiting.last_error or "")
    assert rig.sink.sent == []

    rename("schedule_runs_away", "schedule_runs")
    _ticked(rig, 1800)
    assert _settled(rig, None, row.id).state is RunState.SUCCEEDED
    _ticked(rig, 1800)
    assert len(_runs(rig, None, row.id)) == 1
    assert not rig.engine.read(None, row.id).enabled


def test_a_run_recorded_before_its_start_is_interrupted_and_not_repeated(home: _Home) -> None:
    """The Host died between the record and the launch, so no process has a claim."""
    before = home.host()
    once = ScheduleTrigger(kind="at", timezone="UTC", run_at=T0)
    row = before.engine.create(None, _script("print('fine')", trigger=once))
    with before.databases.host_transaction(write=True) as conn:
        start_run(conn, row.id, T0, pgid=2**31 - 1, now=T0)
    rig = home.host()
    _ticked(rig)
    [run] = _runs(rig, None, row.id)
    assert run.state is RunState.INTERRUPTED
    assert not rig.engine.read(None, row.id).enabled
