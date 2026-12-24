"""A script run that does not end when it is stopped, and a scope whose runs cannot be looked through.

The process is real. Only the signals to it are withheld, as from one that hangs in the kernel."""

from __future__ import annotations

import asyncio
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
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
    RUNS_FILE,
    write_claim,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    RunRow,
    advance_schedule,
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

    def host(self, *agents: UUID) -> Rig:
        """A Host that starts here, as after the one before it was killed."""
        return make_rig(self.path, agents, timers=_Fast(), control=self.control)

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
    assert trouble is not None and f"run of schedule {schedule_id} of" in trouble
    assert f"process {pid} does not end" in trouble
    assert psutil.pid_exists(pid)


@pytest.mark.parametrize("scope", [None, OWNER])
def test_a_run_a_restarted_host_cannot_end_keeps_its_claim_and_its_schedule_waiting(
    home: _Home, scope: UUID | None
) -> None:
    before = home.host(OWNER)
    row = before.engine.create(scope, _script(_HANGS))
    _ticked(before)
    [run] = _runs(before, scope, row.id)

    # This Host is gone; the script it started is not.
    rig = home.host(OWNER)
    other = rig.engine.create(scope, _script("print('fine')"))
    rig.clock.at = T0 + _SLOT
    _ticked(rig)
    _assert_held(rig, scope, row.id, run.pgid)
    assert _runs(rig, scope, row.id) == (run,) and home.claimed(scope, row.id)
    assert "does not end" in (rig.engine.read(scope, row.id).last_error or "")
    with pytest.raises(ValueError, match="already running"):
        _ = rig.engine.run_now(scope, row.id)
    assert _settled(rig, scope, other.id).state is RunState.SUCCEEDED

    # The next Host finds it too, and it is stopped as soon as a signal arrives.
    again = home.host(OWNER)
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
    rig = home.host(OWNER)
    row = rig.engine.create(None, _script("print('fine')"))
    process = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    directory = home.directory(None, row.id)
    directory.mkdir(parents=True)
    write_claim(directory, "mini", OwnedProcess.capture(psutil.Process(process.pid)))

    rig = home.host(OWNER)
    _ticked(rig)
    _assert_held(rig, None, row.id, process.pid)
    assert _runs(rig, None, row.id) == () and home.claimed(None, row.id)

    home.control.on = False
    _ticked(rig)
    assert process.wait(timeout=10) != 0
    _ticked(rig)
    assert rig.engine.trouble() is None and not home.claimed(None, row.id)


def test_a_run_past_its_time_that_does_not_end_holds_its_schedule(home: _Home) -> None:
    rig = home.host(OWNER)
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

    rig = home.host(OWNER)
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
    rig = home.host(OWNER)
    row = rig.engine.create(OWNER, _script(_HANGS))
    _ticked(rig)
    [run] = _runs(rig, OWNER, row.id)
    with pytest.raises(RunsNotEndedError, match=f"schedule {row.id} of .*process {run.pgid} does"):
        rig.engine.release(OWNER)
    assert home.claimed(OWNER, row.id)

    home.control.on = False
    rig.engine.release(OWNER)
    [ended] = _runs(rig, OWNER, row.id)
    assert ended.state is RunState.INTERRUPTED and not home.claimed(OWNER, row.id)


def test_a_one_shot_script_waits_for_the_recovery_however_late_it_is(home: _Home) -> None:
    before = home.host(OWNER)
    once = ScheduleTrigger(kind="at", timezone="UTC", run_at=T0)
    row = before.engine.create(None, _script("print('fine')", trigger=once))

    def rename(name: str, to: str) -> None:
        with before.databases.host_transaction(write=True) as conn:
            _ = conn.execute(f"ALTER TABLE {name} RENAME TO {to}")

    rename("schedule_runs", "schedule_runs_away")
    rig = home.host(OWNER)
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
    before = home.host(OWNER)
    once = ScheduleTrigger(kind="at", timezone="UTC", run_at=T0)
    row = before.engine.create(None, _script("print('fine')", trigger=once))
    with before.databases.host_transaction(write=True) as conn:
        start_run(conn, row.id, T0, pgid=2**31 - 1, now=T0)
    rig = home.host(OWNER)
    _ticked(rig)
    [run] = _runs(rig, None, row.id)
    assert run.state is RunState.INTERRUPTED
    assert not rig.engine.read(None, row.id).enabled


@contextmanager
def _unreadable(path: Path) -> Generator[None]:
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        yield
    finally:
        path.chmod(mode)


@pytest.mark.parametrize("scope", [None, OWNER])
def test_a_claim_that_cannot_be_read_holds_its_schedule_until_it_can(
    home: _Home, scope: UUID | None
) -> None:
    """Taken for no claim, the schedule would start a second process beside the first."""
    home.control.on = False
    before = home.host(OWNER)
    row = before.engine.create(scope, _script(_HANGS))
    _ticked(before)
    [run] = _runs(before, scope, row.id)

    with _unreadable(home.directory(scope, row.id) / CLAIM_FILE):
        rig = home.host(OWNER)
        other = rig.engine.create(scope, _script("print('fine')"))
        _ticked(rig, _SLOT.total_seconds())
        assert CLAIM_FILE in (rig.engine.trouble() or "")
        assert _runs(rig, scope, row.id) == (run,) and home.claimed(scope, row.id)
        assert psutil.pid_exists(run.pgid)
        assert _settled(rig, scope, other.id).state is RunState.SUCCEEDED
        if scope is not None:
            with pytest.raises(RunsNotEndedError, match=CLAIM_FILE):
                rig.engine.release(scope)

    assert _settled(rig, scope, row.id).state is RunState.INTERRUPTED
    assert rig.engine.trouble() is None and not home.claimed(scope, row.id)


def test_a_damaged_claim_holds_its_schedule_until_it_is_removed(home: _Home) -> None:
    home.control.on = False
    before = home.host(OWNER)
    row = before.engine.create(OWNER, _script(_HANGS))
    _ticked(before)
    [run] = _runs(before, OWNER, row.id)
    claim = home.directory(OWNER, row.id) / CLAIM_FILE
    _ = claim.write_text("{")

    rig = home.host(OWNER)
    _ticked(rig, _SLOT.total_seconds())
    assert "remove the file if that process is gone" in (rig.engine.trouble() or "")
    assert _runs(rig, OWNER, row.id) == (run,) and psutil.pid_exists(run.pgid)
    claim.unlink()
    assert _settled(rig, OWNER, row.id).state is RunState.INTERRUPTED
    assert rig.engine.trouble() is None


def test_a_run_by_hand_does_not_replace_a_claim_found_only_then(home: _Home) -> None:
    """The Agent became active after the start, so the request is the first to look through it."""
    home.control.on = False
    before = home.host(OWNER)
    row = before.engine.create(OWNER, _script(_HANGS))
    _ticked(before)
    [run] = _runs(before, OWNER, row.id)
    claim = home.directory(OWNER, row.id) / CLAIM_FILE
    _ = claim.write_text("{")

    rig = home.host()
    rig.databases.agents = (OWNER,)
    rig.clock.at = T0 + timedelta(seconds=1)
    with pytest.raises(ValueError, match="already running"):
        _ = rig.engine.run_now(OWNER, row.id)
    assert claim.read_text() == "{"
    assert _runs(rig, OWNER, row.id) == (run,) and psutil.pid_exists(run.pgid)


def test_an_agent_that_was_not_active_at_the_start_is_looked_through_before_it_leaves(
    home: _Home,
) -> None:
    before = home.host(OWNER)
    row = before.engine.create(OWNER, _script(_HANGS))
    _ticked(before)
    [run] = _runs(before, OWNER, row.id)

    rig = home.host()
    assert rig.engine.trouble() is None
    with pytest.raises(RunsNotEndedError, match=f"process {run.pgid} does not end"):
        rig.engine.release(OWNER)
    assert home.claimed(OWNER, row.id)

    home.control.on = False
    rig.engine.release(OWNER)
    assert not home.claimed(OWNER, row.id)
    assert _runs(rig, OWNER, row.id)[0].state is RunState.INTERRUPTED


def test_a_process_that_got_the_pid_of_an_ended_run_is_not_signalled(home: _Home) -> None:
    """The run could not be ended at first. When it is tried again its process is gone, and another
    one has its pid."""
    rig = home.host(OWNER)
    row = rig.engine.create(None, _script("print('fine')"))
    process = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    identity = OwnedProcess.capture(psutil.Process(process.pid))
    directory = home.directory(None, row.id)
    directory.mkdir(parents=True)
    write_claim(directory, "mini", identity)
    rig = home.host(OWNER)
    _assert_held(rig, None, row.id, process.pid)

    starttime = None if identity.starttime is None else identity.starttime - 1
    write_claim(directory, "mini", OwnedProcess(identity.pid, identity.birth - 100, starttime))
    home.control.on = False
    _ticked(rig)
    assert process.poll() is None
    assert rig.engine.trouble() is None


@pytest.mark.parametrize("since", ["the start", "a later moment"])
def test_a_one_shot_does_not_run_twice_while_its_run_record_cannot_be_read(
    home: _Home, tmp_path: Path, since: str
) -> None:
    """The Host before died with the run recorded and the schedule still due."""
    home.control.on = False
    effects = tmp_path / "effects"
    text = f"with open({str(effects)!r}, 'a') as out: out.write('x')"
    once = ScheduleTrigger(kind="at", timezone="UTC", run_at=T0)
    before = home.host(OWNER)
    row = before.engine.create(OWNER, _script(text, trigger=once))
    _ticked(before)
    assert _settled(before, OWNER, row.id).state is RunState.SUCCEEDED
    with before.databases.agent_transaction(OWNER, write=True) as conn:
        advance_schedule(conn, row.id, next_fire_at=T0, fired_at=None, error=None, now=T0)

    record = home.directory(OWNER, row.id) / RUNS_FILE
    early = home.host(OWNER) if since == "a later moment" else None
    with _unreadable(record):
        rig = early or home.host(OWNER)
        rig.clock.at = T0 + 2 * RETRY_WINDOW
        for _ in range(3):
            _ticked(rig, 1800)
            waiting = rig.engine.read(OWNER, row.id)
            assert waiting.enabled and RUNS_FILE in (waiting.last_error or "")
            assert RUNS_FILE in (rig.engine.trouble() or "")
        with pytest.raises(RunsNotEndedError, match=RUNS_FILE):
            rig.engine.release(OWNER)

    _ticked(rig, 1800)
    assert not rig.engine.read(OWNER, row.id).enabled and rig.engine.trouble() is None
    assert _runs(rig, OWNER, row.id)[0].state is RunState.SUCCEEDED
    assert effects.read_text() == "x"
