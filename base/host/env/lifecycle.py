# meiva:note
# The small effect helpers that execute the pure process-lifecycle plans from
# `base/host/env/process_lifecycle.py`: bounded one-shot commands whose timeout bounds the whole
# tree, signal/target stop helpers (grace -> SIGKILL -> bounded wait/reap), per-kind fd-limit
# application, and the host-death pipe watch. Protocol/SDK/pty/exec-domain drivers stay in their
# adapters and consume the owner's table values; this module is not a process framework.
# meiva:link meiva_meta_harness/host/env/docs/registry.md

from __future__ import annotations

import contextlib
import logging
import math
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import IO, Literal, Unpack, overload

import psutil

from base.clock import SYSTEM_TIMERS, Timers
from base.host.env.process_lifecycle import (
    FdLimit,
    ProcessKind,
    SidecarKind,
    SpawnPlan,
    StopPlan,
    StopReason,
    StopRequest,
    StopTarget,
    fd_limit,
    spawn_plan,
    stop_plan,
)
from base.host.env.processes import ProcessHomes, process_environment
from base.host.proc import PopenOptions
from base.host.proc import run_bounded as _tree_run_bounded
from base.native_process.os_platform import DAEMON_FD_LIMIT, raise_fd_limit
from base.native_process.ownership import OwnedProcess, capture_tree
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL, ProcessControl
from base.paths.home import user_home

__all__ = [
    "StopOutcome",
    "StopResult",
    "apply_fd_limit",
    "apply_spawn_nice",
    "child_environment",
    "observe_process_tree",
    "run_bounded",
    "signal_target",
    "spawn",
    "spawn_logged",
    "stop",
    "stop_process",
    "wait_until_exited",
]

_FORBIDDEN_SPAWN_OPTIONS: frozenset[str] = frozenset(
    {"start_new_session", "process_group", "preexec_fn", "creationflags"}
)
_STOP_POLL_S = 0.02
_LOGGER = logging.getLogger(__name__)


class StopOutcome(StrEnum):
    GRACEFUL = "graceful"
    FORCED = "forced"
    SURVIVED = "survived"


@dataclass(frozen=True, slots=True)
class StopResult:
    outcome: StopOutcome
    returncode: int | None = None
    survivors: tuple[int, ...] = ()


def _positive_timeout(timeout_s: float) -> float:
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(float(timeout_s))
        or timeout_s <= 0
    ):
        raise ValueError(f"timeout_s must be a positive finite number, got {timeout_s!r}")
    return float(timeout_s)


@overload
def run_bounded(
    kind: ProcessKind | str,
    argv: Sequence[str],
    timeout_s: float,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
    capture_output: bool = False,
    input: bytes | str | None = None,
    text: Literal[True],
    **popen_kwargs: Unpack[PopenOptions],
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_bounded(
    kind: ProcessKind | str,
    argv: Sequence[str],
    timeout_s: float,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
    capture_output: bool = False,
    input: bytes | str | None = None,
    text: Literal[False] | None = None,
    **popen_kwargs: Unpack[PopenOptions],
) -> subprocess.CompletedProcess[bytes]: ...


def run_bounded(
    kind: ProcessKind | str,
    argv: Sequence[str],
    timeout_s: float,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
    capture_output: bool = False,
    input: bytes | str | None = None,
    text: bool | None = None,
    **popen_kwargs: Unpack[PopenOptions],
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Run one bounded one-shot command under its kind's spawn plan.

    Session ownership comes only from the process table (`start_new_session` is true only for
    `OWN_SESSION` kinds); a caller-supplied grouping/session option is refused. The existing
    tested tree-bounded `base.host.proc.run_bounded` mechanics execute the bound: on expiry the
    whole captured tree dies before `TimeoutExpired` propagates, with partial output preserved.
    """
    timeout = _positive_timeout(timeout_s)
    plan = stop_plan(kind, StopReason.TIMEOUT, harness=harness, sidecar=sidecar)

    def stop_child(child: SyncProcess) -> None:
        _ = stop_process(child, plan=plan)

    spawn = spawn_plan(kind, harness=harness, sidecar=sidecar)

    def on_spawn(child: SyncProcess) -> None:
        _ = apply_spawn_nice(child.pid, spawn)

    options = _planned_options(spawn, popen_kwargs)
    return _tree_run_bounded(
        argv,
        timeout=timeout,
        capture_output=capture_output,
        input=input,
        text=text,
        on_spawn=on_spawn,
        on_stop=stop_child,
        **options,
    )


def child_environment(
    kind: ProcessKind,
    *,
    environ: Mapping[str, str] | None = None,
    launch_facts: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Apply a child recipe at a local process boundary that has no host configuration object."""
    source = os.environ if environ is None else environ
    home = user_home()
    return process_environment(
        kind,
        environ=source,
        homes=ProcessHomes.from_environment(source, user_home=home),
        launch_facts=launch_facts,
    )


def _planned_options(plan: SpawnPlan, popen_kwargs: PopenOptions) -> PopenOptions:
    for name in _FORBIDDEN_SPAWN_OPTIONS:
        if name in popen_kwargs:
            raise ValueError(f"the process lifecycle owns {name}, not the caller")
    options = PopenOptions(**popen_kwargs)
    options["start_new_session"] = plan.start_new_session
    return options


def apply_spawn_nice(
    pid: int,
    plan: SpawnPlan,
    *,
    getpriority: Callable[[int, int], int] = os.getpriority,
    setpriority: Callable[[int, int, int], None] = os.setpriority,
    getpgid: Callable[[int], int] = os.getpgid,
    getpgrp: Callable[[], int] = os.getpgrp,
) -> int | None:
    """Lower a spawned child's scheduling priority when its lifecycle plan requests one.

    Uses `PRIO_PGRP` only when the plan created the child's own session or group and the OS
    confirms `pid` leads a group distinct from the caller's; otherwise lowers only `pid` via
    `PRIO_PROCESS` so the parent's group is never reniced. Never raises priority and treats
    vanished, refused, or unexpected OS errors as non-fatal so renice cannot break launches.
    """
    target = plan.nice
    if target is None or pid <= 1:
        return None
    which = os.PRIO_PROCESS
    if plan.start_new_session or plan.own_group:
        try:
            child_pgid = getpgid(pid)
            parent_pgid = getpgrp()
        except ProcessLookupError:
            return None
        except OSError as exc:
            _LOGGER.warning(
                "failed to inspect process group for pid %d before renice: %s", pid, exc
            )
            return None
        if child_pgid == pid and child_pgid != parent_pgid:
            which = os.PRIO_PGRP
        elif child_pgid == parent_pgid:
            _LOGGER.warning(
                "refusing PRIO_PGRP renice for pid %d because it shares parent pgid %d",
                pid,
                parent_pgid,
            )
    try:
        current = getpriority(which, pid)
        if current >= target:
            return current
        setpriority(which, pid, target)
    except (ProcessLookupError, PermissionError):
        return None
    except OSError as exc:
        _LOGGER.warning(
            "failed to apply nice=%d for pid %d (which=%d): %s", target, pid, which, exc
        )
        return None
    return target


def spawn(
    kind: ProcessKind,
    argv: Sequence[str],
    *,
    harness: str | None = None,
    env: Mapping[str, str],
    cwd: str | None = None,
    stdin: int | None = None,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
) -> subprocess.Popen[bytes]:
    """Start a byte-stream child for an adapter that owns its protocol."""
    plan = spawn_plan(kind, harness=harness)
    proc = subprocess.Popen(  # noqa: S603
        argv,
        env=env,
        cwd=cwd,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        start_new_session=plan.start_new_session,
        process_group=0 if plan.own_group else None,
    )
    _ = apply_spawn_nice(proc.pid, plan)
    return proc


def spawn_logged(
    kind: ProcessKind, argv: Sequence[str], log_path: Path, *, env: Mapping[str, str]
) -> subprocess.Popen[bytes]:
    """Start a detached child with stdin closed and both output streams in one log."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log:
        return spawn(
            kind, argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
        )


def signal_target(
    target: StopTarget | str,
    pid: int,
    signum: int,
    *,
    process_control: ProcessControl = SYSTEM_PROCESS_CONTROL,
    members: Sequence[OwnedProcess] = (),
) -> bool:
    """Send `signum` to one owned target; an absent or refused target is not an error.

    `GROUP` targets the process group `pid`; `PID` targets the process `pid`; `OBSERVED_TREE`
    signals the captured birth-validated members (falling back to `pid` when no members were
    captured). Returns whether at least one signal delivery was attempted.
    """
    if not isinstance(target, StopTarget):
        raise ValueError(f"unknown stop target: {target!r}")  # noqa: TRY004
    if target is StopTarget.GROUP:
        try:
            process_control.killpg(pid, signum)
        except (ProcessLookupError, PermissionError):
            return False
        return True
    if target is StopTarget.PID:
        try:
            process_control.kill(pid, signum)
        except (ProcessLookupError, PermissionError):
            return False
        return True
    if not members:
        return signal_target(StopTarget.PID, pid, signum, process_control=process_control)
    delivered = False
    for identity in members:
        with contextlib.suppress(psutil.Error, OSError):
            if identity.send_signal(signum):
                delivered = True
    return delivered


def observe_process_tree(pid: int) -> tuple[OwnedProcess, ...]:
    """Record process births before a protocol owner requests graceful close."""
    try:
        root = OwnedProcess.capture(psutil.Process(pid))
    except psutil.Error:
        return ()
    try:
        return tuple(capture_tree(root))
    except psutil.Error:
        return ()


def _capture_root(pid: int) -> tuple[OwnedProcess, ...]:
    try:
        return (OwnedProcess.capture(psutil.Process(pid)),)
    except psutil.Error:
        return ()


def _initial_members(target: StopTarget, pid: int) -> tuple[OwnedProcess, ...]:
    if target is StopTarget.OBSERVED_TREE:
        return observe_process_tree(pid)
    if target is StopTarget.GROUP:
        return observe_process_tree(pid)
    return _capture_root(pid)


def _members_alive(members: Sequence[OwnedProcess]) -> bool:
    return any(identity.live() for identity in members)


def _target_alive(
    target: StopTarget,
    pid: int,
    *,
    process: subprocess.Popen[bytes] | subprocess.Popen[str] | None,
    process_control: ProcessControl,
    members: Sequence[OwnedProcess],
) -> bool:
    if target is StopTarget.GROUP:
        # A session can still have members after its leader exits and reparents them.
        if process is not None:
            _ = process.poll()
        try:
            process_control.killpg(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    if target is StopTarget.OBSERVED_TREE:
        return _members_alive(members)
    if process is not None:
        return process.poll() is None
    if members:
        return _members_alive(members)
    try:
        process_control.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_until_exited(alive: Callable[[], bool], timeout_s: float, timers: Timers) -> bool:
    """Wait within a shared budget while the adapter reports its target alive."""
    deadline = timers.monotonic() + max(0.0, timeout_s)
    while True:
        if not alive():
            return True
        remaining = deadline - timers.monotonic()
        if remaining <= 0:
            return False
        timers.sleep(min(_STOP_POLL_S, remaining))


def _reap(
    process: subprocess.Popen[bytes] | subprocess.Popen[str] | None,
    timeout_s: float,
) -> int | None:
    if process is None:
        return None
    if process.returncode is not None:
        return process.returncode
    try:
        return process.wait(timeout=max(0.0, timeout_s))
    except subprocess.TimeoutExpired:
        return None


def _send(
    target: StopTarget,
    pid: int,
    signum: int,
    *,
    process_control: ProcessControl,
    members: Sequence[OwnedProcess],
) -> None:
    _ = signal_target(target, pid, signum, process_control=process_control, members=members)


SyncProcess = subprocess.Popen[bytes] | subprocess.Popen[str]


def _process_target(
    target: int | SyncProcess, process: SyncProcess | None
) -> tuple[int, SyncProcess | None]:
    if isinstance(target, subprocess.Popen):
        if process is not None and process is not target:
            raise ValueError("pass the process once, not both as handle and process")
        return int(target.pid), target
    return target, process


def _request_stop(
    plan: StopPlan,
    process: SyncProcess | None,
    *,
    alive: Callable[[], bool],
    timers: Timers,
    request: Callable[[], None] | None,
    request_pending: Callable[[], bool] | None,
) -> None:
    if request is not None:
        request()
    elif (
        plan.request is StopRequest.STDIN_EOF and process is not None and process.stdin is not None
    ):
        with contextlib.suppress(OSError, ValueError):
            process.stdin.close()
    else:
        raise ValueError(f"{plan.request.value} stop requires the owning adapter's request hook")
    waiting = alive if request_pending is None else lambda: alive() and request_pending()
    _ = wait_until_exited(waiting, plan.request_grace_s, timers)


def stop_process(
    target: int | SyncProcess,
    *,
    plan: StopPlan,
    timers: Timers = SYSTEM_TIMERS,
    process_control: ProcessControl = SYSTEM_PROCESS_CONTROL,
    process: SyncProcess | None = None,
    request: Callable[[], None] | None = None,
    observed: Sequence[OwnedProcess] | None = None,
    request_pending: Callable[[], bool] | None = None,
) -> StopResult:
    """Execute one pure stop plan against a real process/target.

    Protocol/SDK/pty close requests are adapter-owned: when the plan names one, the owning
    adapter passes its `request` hook (or a sync `Popen` with stdin for `STDIN_EOF`). The helper
    then waits the request grace, signals the target, waits the kind's grace, escalates with the
    kill signal, waits the kill bound, and reaps a direct child handle. It never signals a group
    that an inherited/unit child shares with its parent.
    """
    pid, process = _process_target(target, process)
    stop_target = plan.target
    members = _initial_members(stop_target, pid) if observed is None else observed
    if observed is not None and stop_target is not StopTarget.OBSERVED_TREE:
        raise ValueError("Explicit process births require the observed-tree stop plan")

    def alive() -> bool:
        return _target_alive(
            stop_target,
            pid,
            process=process,
            process_control=process_control,
            members=members,
        )

    if plan.request is not StopRequest.NONE:
        _request_stop(
            plan,
            process,
            alive=alive,
            timers=timers,
            request=request,
            request_pending=request_pending,
        )

    if not alive():
        return StopResult(StopOutcome.GRACEFUL, _reap(process, plan.kill_wait_s))

    _send(
        stop_target,
        pid,
        plan.signal,
        process_control=process_control,
        members=members,
    )
    if wait_until_exited(alive, plan.grace_s, timers):
        return StopResult(StopOutcome.GRACEFUL, _reap(process, plan.kill_wait_s))

    _send(
        stop_target,
        pid,
        plan.kill_signal,
        process_control=process_control,
        members=members,
    )
    if wait_until_exited(alive, plan.kill_wait_s, timers):
        return StopResult(StopOutcome.FORCED, _reap(process, plan.kill_wait_s))

    survivors = tuple(identity.pid for identity in members if identity.live())
    if not survivors and alive():
        survivors = (pid,)
    return StopResult(StopOutcome.SURVIVED, _reap(process, 0.0), survivors)


def stop(
    kind: ProcessKind | str,
    target: int | SyncProcess,
    reason: StopReason | str = StopReason.STOP,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
    process: SyncProcess | None = None,
    request: Callable[[], None] | None = None,
    timers: Timers = SYSTEM_TIMERS,
    process_control: ProcessControl = SYSTEM_PROCESS_CONTROL,
) -> StopResult:
    """Resolve the kind/reason stop plan and execute it against the real target."""
    plan = stop_plan(kind, reason, harness=harness, sidecar=sidecar)
    return stop_process(
        target,
        plan=plan,
        timers=timers,
        process_control=process_control,
        process=process,
        request=request,
    )


def apply_fd_limit(
    kind: ProcessKind | str,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
) -> int | None:
    """Apply the kind's soft open-file limit at its process entry; None means inherit."""
    if fd_limit(kind, harness=harness, sidecar=sidecar) is not FdLimit.DAEMON_FD_LIMIT:
        return None
    return raise_fd_limit(DAEMON_FD_LIMIT)
