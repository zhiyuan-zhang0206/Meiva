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


def running_process(pid: int) -> OwnedProcess | None:
    """The process that has `pid` now."""
    try:
        return OwnedProcess.capture(psutil.Process(pid))
    except psutil.NoSuchProcess:
        return None


class _Members:
    """The processes seen in one tree. A child that led its own session stays known after its
    parent exits, because it was seen before."""

    def __init__(
        self,
        tree: OwnedTree,
        process_control: ProcessControl,
        running: Callable[[int], OwnedProcess | None],
    ) -> None:
        self._tree = tree
        self._process_control = process_control
        self._running = running
        self._seen: set[OwnedProcess] = set()
        self.foreign = False

    def observe(self) -> tuple[OwnedProcess, ...]:
        """The live members, parents before the children they started."""
        leader = self._leader()
        if leader is not None and not self.foreign:
            retain_processes(self._seen, [leader])
        if self._tree.own_session and not self.foreign:
            session = self._session()
            # A new process can take the PID of a leader that is gone, and lead a session of the
            # same number, while the processes are listed.
            _ = self._leader()
            if not self.foreign:
                retain_processes(self._seen, session)
        for member in tuple(self._seen):
            retain_processes(self._seen, capture_tree(member))
        live = (member for member in self._seen if member.live())
        return tuple(sorted(live, key=lambda member: (member.birth, member.pid)))

    def _leader(self) -> OwnedProcess | None:
        leader = self._running(self._tree.pid)
        self.foreign = leader is not None and leader.birth != self._tree.started_at
        return leader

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
    tree: OwnedTree,
    *,
    plan: StopPlan,
    process_control: ProcessControl,
    timers: Timers = SYSTEM_TIMERS,
    request: Callable[[], None] | None = None,
    running: Callable[[int], OwnedProcess | None] = running_process,
) -> OwnedStop:
    """Stop the recorded process, its session if it leads one, and every descendant, pinning each
    birth before signaling. Raises when one of them is still alive at the end."""
    members = _Members(tree, process_control, running)
    found = members.observe()
    if not found:
        return OwnedStop.FOREIGN if members.foreign else OwnedStop.ABSENT
    if request is not None:
        request()
        found = _wait(members, plan.request_grace_s, timers)
    for signum, grace in ((plan.signal, plan.grace_s), (plan.kill_signal, plan.kill_wait_s)):
        if not found:
            return OwnedStop.STOPPED
        # Parents first: a shell that outlives its command would run the next one.
        _ = signal_target(
            StopTarget.OBSERVED_TREE,
            found[0].pid,
            signum,
            members=found,
            process_control=process_control,
        )
        found = _wait(members, grace, timers)
    if found:
        raise OwnedTreeSurvivedError(tree.pid, tuple(member.pid for member in found))
    return OwnedStop.STOPPED


def _wait(members: _Members, grace: float, timers: Timers) -> tuple[OwnedProcess, ...]:
    deadline = timers.monotonic() + grace
    while found := members.observe():
        remaining = deadline - timers.monotonic()
        if remaining <= 0:
            break
        timers.sleep(min(0.02, remaining))
    return found
