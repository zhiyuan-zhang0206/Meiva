"""An own-session child can be reaped from its recorded process birth."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import psutil

from base.clock import SYSTEM_TIMERS, Timers
from base.host.env.lifecycle import signal_target
from base.host.env.process_lifecycle import StopPlan, StopTarget
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import ProcessControl


@dataclass(frozen=True, slots=True)
class OwnedSession:
    pid: int
    pgid: int
    started_at: float

    def __post_init__(self) -> None:
        if self.pid <= 1 or self.pgid != self.pid or self.started_at <= 0:
            raise ValueError("Invalid own-session process identity")


def capture_owned_session(pid: int, *, process_control: ProcessControl) -> OwnedSession:
    leader = OwnedProcess.capture(psutil.Process(pid))
    pgid = process_control.getpgid(pid)
    if process_control.getsid(pid) != pid or not leader.live():
        raise RuntimeError(f"PID {pid} is not an observable session leader")
    return OwnedSession(pid, pgid, leader.birth)


def _verify_leader(session: OwnedSession, process_control: ProcessControl) -> None:
    try:
        leader = OwnedProcess.capture(psutil.Process(session.pid))
        if leader.birth != session.started_at or (
            leader.live()
            and (
                process_control.getsid(leader.pid) != session.pid
                or process_control.getpgid(leader.pid) != session.pgid
            )
        ):
            raise RuntimeError(f"Process identity changed for own-session PID {session.pid}")
    except (psutil.NoSuchProcess, ProcessLookupError):
        return


def _members(session: OwnedSession, process_control: ProcessControl) -> tuple[OwnedProcess, ...]:
    # A remaining member pins its session ID after the leader exits.
    _verify_leader(session, process_control)
    members: list[OwnedProcess] = []
    for process in psutil.process_iter():
        try:
            if process_control.getsid(process.pid) != session.pid:
                continue
            identity = OwnedProcess.capture(process)
            if identity.birth < session.started_at or (
                identity.pid == session.pid and identity.birth != session.started_at
            ):
                raise RuntimeError(f"Process identity changed for own-session PID {session.pid}")
            if identity.live() and process_control.getsid(identity.pid) == session.pid:
                members.append(identity)
        except (psutil.NoSuchProcess, ProcessLookupError):
            continue
    _verify_leader(session, process_control)
    return tuple(members)


def stop_owned_session(
    session: OwnedSession,
    *,
    plan: StopPlan,
    process_control: ProcessControl,
    timers: Timers = SYSTEM_TIMERS,
    request: Callable[[], None] | None = None,
) -> None:
    """Reap a session including orphaned descendants, pinning each birth before signaling."""
    if plan.target is not StopTarget.GROUP:
        raise ValueError("Stopping an own-session process requires the group lifecycle plan")
    if request is not None:
        request()
        if _wait(session, plan.request_grace_s, timers, process_control):
            return
    for signum, grace in ((plan.signal, plan.grace_s), (plan.kill_signal, plan.kill_wait_s)):
        members = _members(session, process_control)
        if not members:
            return
        _signal_members(members, signum, process_control)
        if _wait(session, grace, timers, process_control):
            return
    raise RuntimeError(f"Process session {session.pid} survived its bounded stop")


def _wait(
    session: OwnedSession,
    grace: float,
    timers: Timers,
    process_control: ProcessControl,
) -> bool:
    deadline = timers.monotonic() + grace
    while _members(session, process_control):
        remaining = deadline - timers.monotonic()
        if remaining <= 0:
            return False
        timers.sleep(min(0.02, remaining))
    return True


def _signal_members(
    members: Sequence[OwnedProcess], signum: int, process_control: ProcessControl
) -> None:
    _ = signal_target(
        StopTarget.OBSERVED_TREE,
        members[0].pid,
        signum,
        members=members,
        process_control=process_control,
    )
