# meiva:note
# The process of a script run: whether it goes on and how it is stopped. The engine
# decides what follows for the schedule.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md

from __future__ import annotations

import subprocess
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from base.clock import Timers
from base.host.env.lifecycle import stop_process, wait_until_exited
from base.host.env.process_lifecycle import ProcessKind, StopReason, stop_plan
from base.native_process.process_control import ProcessControl

from .plan import RunObservation, RunVerdict, settle_run
from .run_files import ClaimUnverifiableError, claimed_process
from .store import RunRow


# meiva:note
# A script run the engine has to see end. `child` is its process when this host started it.
# `verdict` is how it ended once that is known. A run that outlives its stop stays, with `going_on`
# as the reason: its schedule starts no other run, its claim and its `running` record are kept, and
# each tick stops it again. A host that restarts meanwhile finds the claim.
@dataclass(slots=True)
class ScriptRun:
    record: RunRow
    directory: Path
    child: subprocess.Popen[bytes] | None
    deadline: datetime
    verdict: RunVerdict | None = None
    going_on: str = ""

    # How a run that this host started has ended, or None while it goes on.
    def look(self, now: datetime) -> RunVerdict | None:
        returncode = None if self.child is None else self.child.poll()
        return settle_run(
            RunObservation(
                group_alive=returncode is None,
                past_deadline=now >= self.deadline,
                host_restarted=False,
                returncode=returncode,
            )
        )


# meiva:note
# The one answer to whether the process of a run is still there: its pid, or None when it is gone.
# Raises `ClaimUnverifiableError` when that cannot be told, and the run then counts as going on. A
# child of this host is known without its claim: its pid is nobody else's until its exit is taken.
def running_process(
    directory: Path, machine: str, child: subprocess.Popen[bytes] | None
) -> int | None:
    if child is not None:
        return child.pid if child.poll() is None else None
    claimed = claimed_process(directory, machine)
    return None if claimed is None else claimed.pid


@dataclass(frozen=True, slots=True)
class ScriptStop:
    machine: str
    timers: Timers
    control: ProcessControl

    # meiva:note
    # Stop a run's process group. Returns None once its process is gone, else why the run may go on.
    # Before each signal it asks again whose the pid is. `wait` is for a first stop; one that is
    # repeated every second only signals and looks, since the engine's lock is held meanwhile.
    def __call__(
        self, directory: Path, child: subprocess.Popen[bytes] | None, *, wait: bool
    ) -> str | None:
        plan = stop_plan(ProcessKind.SCHEDULE, StopReason.STOP)

        def there() -> bool:
            return running_process(directory, self.machine, child) is not None

        try:
            pid = running_process(directory, self.machine, child)
            if child is not None and wait:
                # Also what an exited leader left in its group.
                _ = stop_process(child, plan=plan, timers=self.timers, process_control=self.control)
            elif pid is not None:
                _ = stop_process(
                    pid,
                    plan=replace(plan, kill_wait_s=0.0),
                    timers=self.timers,
                    process_control=self.control,
                )
                _ = wait_until_exited(there, plan.kill_wait_s if wait else 0.0, self.timers)
            return f"process {pid} does not end" if there() else None
        except ClaimUnverifiableError as exc:
            return str(exc)
