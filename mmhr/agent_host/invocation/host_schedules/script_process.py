# meiva:note
# The process of a script run: whether it goes on and how it is stopped. The engine
# decides what follows for the schedule.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Final, NamedTuple
from uuid import UUID

import psutil

from base.clock import Timers
from base.host.env.agent_env import (
    AGENT_ID_ENV,
    HOST_NAME_ENV,
    HOST_SCHEDULE_SDK_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
    MEIVA_WORKSPACE_ENV,
    SCHEDULE_ID_ENV,
    SCHEDULE_RESULT_PATH_ENV,
    SCHEDULED_FOR_ENV,
)
from base.host.env.lifecycle import apply_spawn_nice, stop_process, wait_until_exited
from base.host.env.process_lifecycle import ProcessKind, StopReason, spawn_plan, stop_plan
from base.host.env.processes import ProcessHomes, process_environment
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import ProcessControl
from base.paths import agent_workspace_path

from .plan import RunObservation, RunState, RunVerdict, settle_run
from .run_files import ClaimUnverifiableError, claimed_process, write_claim
from .store import RunRow, ScheduleRow, format_instant

RUNNER_MODULE: Final[str] = "mmhr.agent_host.invocation.host_schedules.script_runner"


class ScriptAbandonedError(RuntimeError):
    """The script started and was stopped because its process could not be recorded."""


class RunsNotEndedError(RuntimeError):
    """A script run started here may still go on, so what asked for its end must wait."""


@dataclass(frozen=True, slots=True)
class ScriptLaunch:
    interpreter: Path
    environ: Mapping[str, str]
    work_root: Path
    homes: ProcessHomes
    node: str
    sdk_socket: Path
    # The workspace an agent is registered with now; raises `LookupError` for an unknown agent.
    agent_workspace: Callable[[UUID], Path]
    # Reads the release's built-in scripts by name, for rows whose `script_ref` is
    # `builtin:<name>`. Read at each fire, so a list that cannot be read fails only such a fire.
    builtins: Callable[[], Mapping[str, Path]] = field(default=dict[str, Path])


class ScheduleRun(NamedTuple):
    """One script run: owner UUID (None for the node's), schedule id, and nominal slot."""

    owner: UUID | None
    schedule_id: int
    nominal: datetime


type RegisterProcess = Callable[[int, ScheduleRun], None]


def operation_key(scope: UUID | None, schedule_id: int, nominal: datetime) -> str:
    owner = "node" if scope is None else str(scope)
    return f"schedule:{owner}:{schedule_id}:{format_instant(nominal)}"


def interrupted_verdict(reason: str) -> RunVerdict:
    return RunVerdict(kill=True, state=RunState.INTERRUPTED, error=reason)


def going_on_reason(slot: ScheduleRun, run: ScriptRun) -> str:
    return f"a run of schedule {slot.schedule_id} of {slot.owner or 'this node'}: {run.going_on}"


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
    result_path: Path | None = None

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


def build_script_environment(
    *,
    owner: UUID | None,
    nominal: datetime,
    row: ScheduleRow,
    result_path: Path,
    node: str,
    sdk_socket: Path,
    environ: Mapping[str, str],
    homes: ProcessHomes,
) -> dict[str, str]:
    """Build the closed environment for one scheduled Python script child."""
    facts = {
        HOST_NAME_ENV: node,
        HOST_SCHEDULE_SDK_SOCKET_ENV: str(sdk_socket),
        "TZ": row.trigger.timezone,
        SCHEDULE_ID_ENV: str(row.id),
        SCHEDULED_FOR_ENV: format_instant(nominal),
        SCHEDULE_RESULT_PATH_ENV: str(result_path),
    }
    if owner is not None:
        # An agent's script calls the SDK as its owner; its messages name the schedule.
        facts[AGENT_ID_ENV] = str(owner)
        facts[MEIVA_WORKSPACE_ENV] = str(agent_workspace_path(homes.meiva_home, owner))
        facts[HOST_SDK_SOCKET_ENV] = str(sdk_socket)
    return process_environment(
        ProcessKind.SCHEDULE,
        environ=environ,
        homes=homes,
        launch_facts=facts,
    )


def spawn_script_child(
    *,
    interpreter: Path,
    isolated: bool,
    script_file: str,
    workdir: Path,
    environment: Mapping[str, str],
    log: BinaryIO,
) -> subprocess.Popen[bytes]:
    """Launch `script_file` through `script_runner` in its own process group."""
    isolation = ("-I",) if isolated else ()
    plan = spawn_plan(ProcessKind.SCHEDULE)
    proc = subprocess.Popen(  # noqa: S603 - the interpreter and a fixed module
        [str(interpreter), *isolation, "-B", "-m", RUNNER_MODULE, script_file],
        cwd=workdir,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=plan.start_new_session,
    )
    _ = apply_spawn_nice(proc.pid, plan)
    return proc


def record_script_claim(workdir: Path, node: str, pid: int) -> None:
    """Persist the birth claim for a live child process; skip if already exited."""
    with suppress(psutil.NoSuchProcess):
        birth = OwnedProcess.capture(psutil.Process(pid))
        write_claim(workdir, node, birth)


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
