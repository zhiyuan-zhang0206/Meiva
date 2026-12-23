"""Stop a process and everything it started, from the birth recorded when it started."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

import psutil

from base.clock import SYSTEM_TIMERS, Timers
from base.host.env.lifecycle import signal_target
from base.host.env.process_lifecycle import StopPlan, StopTarget
from base.native_process.ownership import OwnedProcess, capture_tree, retain_processes
from base.native_process.process_control import ProcessControl


@dataclass(frozen=True, slots=True)
class OwnedTree:
    pid: int
    pgid: int
    started_at: float

    def __post_init__(self) -> None:
        if self.pid <= 1 or self.pgid <= 1 or self.started_at <= 0:
            raise ValueError("Invalid process identity")

    @property
    def own_session(self) -> bool:
        return self.pgid == self.pid


class OwnedStop(StrEnum):
    ABSENT = "absent"
    STOPPED = "stopped"
    # Another process has the recorded PID now; it was left alone.
    FOREIGN = "foreign"


class OwnedTreeSurvivedError(RuntimeError):
    def __init__(self, pid: int, survivors: tuple[int, ...]) -> None:
        super().__init__(f"Process {pid} or its children survived their bounded stop: {survivors}")
        self.survivors = survivors


def capture_owned_tree(pid: int, *, process_control: ProcessControl) -> OwnedTree | None:
    """The identity of a running process, or None when it already ended."""
    try:
        leader = OwnedProcess.capture(psutil.Process(pid))
        pgid = process_control.getpgid(pid)
    except (psutil.NoSuchProcess, ProcessLookupError):
        return None
    if not leader.live():
        return None
    return OwnedTree(pid, pgid, leader.birth)


class OwnedTreeStop:
    """Stops the recorded process, its session if it leads one, and every descendant. A caller
    that tries again after a failure keeps this object: it remembers the members it has seen.

    A later attempt looks up the session by its number only while a member it remembers is still
    in it. The system gives no new process a PID that is the ID of a session with a member left:
    XNU skips it when it picks one (`session_find_locked` in `forkproc`, bsd/kern/kern_fork.c),
    and Linux does not free it (`pid_has_task` over every PID type in `__change_pid`,
    kernel/pid.c). Without such a member, the number can belong to a session of others by now.
    The first attempt has no such proof when the leader has crashed; it looks all the same, or
    nothing would stop what a crashed CLI left behind."""

    def __init__(self, tree: OwnedTree, process_control: ProcessControl) -> None:
        self._tree = tree
        self._process_control = process_control
        # A child that led its own session stays known after its parent exits.
        self._seen: set[OwnedProcess] = set()
        self._foreign = False
        self._attempts = 0

    def attempt(
        self,
        *,
        plan: StopPlan,
        timers: Timers = SYSTEM_TIMERS,
        request: Callable[[], None] | None = None,
    ) -> OwnedStop:
        """Pin each birth before signaling. Raises when a member is still alive at the end."""
        self._attempts += 1
        found = self._observe()
        if not found:
            return OwnedStop.FOREIGN if self._foreign else OwnedStop.ABSENT
        if request is not None:
            request()
            found = self._wait(plan.request_grace_s, timers)
        for signum, grace in (
            (plan.signal, plan.grace_s),
            (plan.kill_signal, plan.kill_wait_s),
        ):
            if not found:
                return OwnedStop.STOPPED
            # Parents first: a shell that outlives its command would run the next one.
            _ = signal_target(
                StopTarget.OBSERVED_TREE,
                found[0].pid,
                signum,
                members=found,
                process_control=self._process_control,
            )
            found = self._wait(grace, timers)
        if found:
            raise OwnedTreeSurvivedError(self._tree.pid, tuple(member.pid for member in found))
        return OwnedStop.STOPPED

    def _wait(self, grace: float, timers: Timers) -> tuple[OwnedProcess, ...]:
        deadline = timers.monotonic() + grace
        while found := self._observe():
            remaining = deadline - timers.monotonic()
            if remaining <= 0:
                break
            timers.sleep(min(0.02, remaining))
        return found

    def _observe(self) -> tuple[OwnedProcess, ...]:
        """The live members, parents before the children they started."""
        try:
            leader = OwnedProcess.capture(psutil.Process(self._tree.pid))
        except psutil.NoSuchProcess:
            leader = None
        self._foreign = leader is not None and leader.birth != self._tree.started_at
        if leader is not None and not self._foreign:
            retain_processes(self._seen, [leader])
        if self._tree.own_session and not self._foreign:
            session = self._session()
            # A member that is in the session after the listing was in it all the time.
            if self._attempts == 1 or any(map(self._in_session, self._seen)):
                retain_processes(self._seen, session)
        for member in tuple(self._seen):
            retain_processes(self._seen, capture_tree(member))
        live = (member for member in self._seen if member.live())
        return tuple(sorted(live, key=lambda member: (member.birth, member.pid)))

    def _in_session(self, member: OwnedProcess) -> bool:
        try:
            session = self._process_control.getsid(member.pid)
        except ProcessLookupError:
            return False
        return session == self._tree.pid and member.live()

    def _session(self) -> list[OwnedProcess]:
        # A remaining member pins its session ID after the leader exits.
        members: list[OwnedProcess] = []
        for process in psutil.process_iter():
            try:
                if self._process_control.getsid(process.pid) != self._tree.pid:
                    continue
                identity = OwnedProcess.capture(process)
                if (
                    identity.birth >= self._tree.started_at
                    and self._process_control.getsid(identity.pid) == self._tree.pid
                ):
                    members.append(identity)
            except (psutil.NoSuchProcess, ProcessLookupError):
                continue
        return members


def stop_owned_tree(
    tree: OwnedTree, *, plan: StopPlan, process_control: ProcessControl
) -> OwnedStop:
    """One attempt to stop the tree, by a caller that has seen none of its members."""
    return OwnedTreeStop(tree, process_control).attempt(plan=plan)
