# meiva:note
# The process of a script run: whether it goes on, how it is stopped and what an earlier host left
# running. The engine decides what follows for the schedule.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md

from __future__ import annotations

import subprocess
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import psutil

from base.clock import Timers
from base.host.env.lifecycle import StopOutcome, stop_process
from base.host.env.process_lifecycle import ProcessKind, StopReason, stop_plan
from base.native_process.process_control import ProcessControl

from .plan import RunObservation, RunState, RunVerdict, settle_run
from .run_files import claimed_process, clear_claim
from .store import RunRow

# The leader of a run's process group; a pid when an earlier host started it.
type ScriptProcess = subprocess.Popen[bytes] | int


# meiva:note
# A script run the engine has to see end. `verdict` is how it ended once that is known. A run that
# outlives its stop keeps its verdict, its claim and its `running` record: its schedule starts no other
# run and each tick stops it again, and a host that restarts meanwhile finds the claim.
@dataclass(slots=True)
class ScriptRun:
    record: RunRow
    process: ScriptProcess
    deadline: datetime
    verdict: RunVerdict | None = None

    # How a run that this host started has ended, or None while it goes on.
    def look(self, now: datetime) -> RunVerdict | None:
        returncode = None if isinstance(self.process, int) else self.process.poll()
        return settle_run(
            RunObservation(
                group_alive=returncode is None,
                past_deadline=now >= self.deadline,
                host_restarted=False,
                returncode=returncode,
            )
        )


def interrupted(record: RunRow, process: ScriptProcess, reason: str) -> ScriptRun:
    verdict = RunVerdict(kill=True, state=RunState.INTERRUPTED, error=reason)
    return ScriptRun(record, process, record.started_at, verdict)


# meiva:note
# Stop a run's whole process group; whether it is gone. The first stop waits for the end. A later one
# (`again`) is repeated every second, so it only signals and looks: the engine's lock is held meanwhile.
def stop_script(
    process: ScriptProcess, timers: Timers, control: ProcessControl, *, again: bool = False
) -> bool:
    plan = stop_plan(ProcessKind.SCHEDULE, StopReason.STOP)
    if again:
        plan = replace(plan, kill_wait_s=0.0)
    done = stop_process(process, plan=plan, timers=timers, process_control=control)
    if done.outcome is not StopOutcome.SURVIVED:
        return True
    return not _group_runs(process if isinstance(process, int) else process.pid, control)


# Whether anything of a process group can still act. A group also exists while a killed member waits
# for its parent to take its exit status, which some containers never do; such a member runs nothing.
def _group_runs(pgid: int, control: ProcessControl) -> bool:
    for pid in psutil.pids():
        with suppress(ProcessLookupError, psutil.NoSuchProcess):
            if control.getpgid(pid) != pgid:
                continue
            if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                return True
    return False


# meiva:note
# Stop what an earlier host left running under `root`, one directory for each schedule, and remove the
# claims of what is gone. Returns the pid of each schedule's run that did not end. Such a run is
# stopped only if its claim proves the process is still that run: after a reboot, or on another
# machine, the same pid is somebody else's. `skip` names the schedules whose run is known here.
def stop_claimed(
    root: Path, machine: str, *, skip: Callable[[int], bool], stop: Callable[[int], bool]
) -> dict[int, int]:
    alive: dict[int, int] = {}
    for directory in root.glob("*/"):
        # The engine makes a claim only in a directory named by a schedule's id.
        schedule_id = int(directory.name) if directory.name.isdecimal() else None
        if schedule_id is None or skip(schedule_id):
            continue
        pid = claimed_process(directory, machine)
        if pid is not None and not stop(pid):
            alive[schedule_id] = pid
        else:
            clear_claim(directory)
    return alive
