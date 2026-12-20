"""In-memory `ProcessSupervisor` for host-deploy and port tests.

It records each lifecycle call, keeps service states and pids in memory, writes installed unit
files to the paths the caller names, and lets a test script transient query failures or inspect the
resulting services without spawning `launchctl` or patching `subprocess`.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from stat import S_IMODE
from typing import Literal

from base.host.atomic_io import write_bytes_atomic
from meiva_meta_harness.host.system.process_supervisor import (
    PhaseScope,
    ProcessStatus,
    ServiceRef,
    ServiceState,
    UnitSpec,
    no_phase,
)

SupervisorAction = Literal["install", "start", "stop", "restart", "reload", "remove"]


def _unit_is_current(unit: UnitSpec) -> bool:
    try:
        return (
            unit.path.is_file()
            and not unit.path.is_symlink()
            and S_IMODE(unit.path.stat().st_mode) == (unit.mode & 0o777)
            and unit.path.read_bytes() == unit.content
        )
    except OSError:
        return False


@dataclass(frozen=True, slots=True)
class SupervisorCall:
    """One recorded supervisor operation, named by its port method."""

    action: SupervisorAction
    service: ServiceRef
    unit_path: Path | None = None
    old_pid: int | None = None
    pid: int | None = None
    started: bool = False
    replace_loaded: bool = False


class FakeProcessSupervisor:
    """A stateful in-memory supervisor: services default to `NOT_LOADED`."""

    def __init__(
        self,
        *,
        initial: Mapping[ServiceRef, ProcessStatus] | None = None,
        on_start: Callable[[ServiceRef, int, Path | None], None] | None = None,
        first_pid: int = 1000,
    ) -> None:
        self.calls: list[SupervisorCall] = []
        self.units: dict[ServiceRef, UnitSpec] = {}
        self.status_calls: list[ServiceRef] = []
        self.scripted_status_returns = 0
        self._states: dict[ServiceRef, ProcessStatus] = dict(initial or {})
        self._scripts: dict[ServiceRef, deque[ProcessStatus]] = {}
        self._on_start = on_start
        self._next_pid = first_pid

    def current(self, service: ServiceRef) -> ProcessStatus:
        """The current state of `service` without recording a query."""
        return self._states.get(service, ProcessStatus(ServiceState.NOT_LOADED))

    def set_status(self, service: ServiceRef, status: ProcessStatus) -> None:
        """Set the persistent state a test wants `status` and lifecycle calls to see."""
        self._states[service] = status

    def set_running(self, service: ServiceRef, pid: int) -> None:
        self.set_status(service, ProcessStatus(ServiceState.RUNNING, pid))

    def script_status(self, service: ServiceRef, *statuses: ProcessStatus) -> None:
        """Answer the next `status` queries for `service` with these results, in order."""
        queue = self._scripts.setdefault(service, deque())
        queue.extend(statuses)

    def install(
        self,
        unit: UnitSpec,
        *,
        start: bool = False,
        replace_loaded: bool = True,
    ) -> None:
        self.units[unit.service] = unit
        if not _unit_is_current(unit):
            write_bytes_atomic(unit.path, unit.content, mode=unit.mode)
        if start:
            if replace_loaded:
                self._states[unit.service] = ProcessStatus(ServiceState.NOT_LOADED)
            _ = self._start(unit.service, unit.path)
        self.calls.append(
            SupervisorCall(
                "install",
                unit.service,
                unit_path=unit.path,
                pid=self.current(unit.service).pid,
                started=start,
                replace_loaded=replace_loaded,
            )
        )

    def start(
        self,
        service: ServiceRef,
        *,
        unit_path: Path | None = None,
        phase: PhaseScope = no_phase,
    ) -> None:
        status = self.current(service)
        old_pid = status.pid
        if (
            status.state in (ServiceState.NOT_LOADED, ServiceState.UNKNOWN)
            and unit_path is not None
        ) or old_pid is None:
            with phase("bootstrap"):
                _ = self._start(service, unit_path)
        self.calls.append(
            SupervisorCall(
                "start",
                service,
                unit_path=unit_path,
                old_pid=old_pid,
                pid=self.current(service).pid,
            )
        )

    def stop(self, service: ServiceRef, *, timeout_s: float) -> None:
        del timeout_s
        old_pid = self.current(service).pid
        self._states[service] = ProcessStatus(ServiceState.NOT_LOADED)
        self.calls.append(SupervisorCall("stop", service, old_pid=old_pid))

    def restart(
        self,
        service: ServiceRef,
        *,
        timeout_s: float,
        unit_path: Path | None = None,
        phase: PhaseScope = no_phase,
    ) -> None:
        del timeout_s
        status = self.current(service)
        old_pid = status.pid
        if (
            status.state in (ServiceState.NOT_LOADED, ServiceState.UNKNOWN)
            and unit_path is not None
        ) or old_pid is None:
            with phase("bootstrap"):
                _ = self._start(service, unit_path)
        else:
            with phase("bootout"):
                self._states[service] = ProcessStatus(ServiceState.STOPPED)
            with phase("bootstrap"):
                _ = self._start(service, unit_path)
        self.calls.append(
            SupervisorCall(
                "restart",
                service,
                unit_path=unit_path,
                old_pid=old_pid,
                pid=self.current(service).pid,
            )
        )

    def reload(
        self,
        service: ServiceRef,
        *,
        unit_path: Path,
        timeout_s: float,
        phase: PhaseScope = no_phase,
    ) -> int | None:
        del timeout_s
        old_pid = self.current(service).pid
        with phase("bootout"):
            self._states[service] = ProcessStatus(ServiceState.NOT_LOADED)
        with phase("bootstrap"):
            _ = self._start(service, unit_path)
        self.calls.append(
            SupervisorCall(
                "reload",
                service,
                unit_path=unit_path,
                old_pid=old_pid,
                pid=self.current(service).pid,
            )
        )
        return old_pid

    def status(self, service: ServiceRef) -> ProcessStatus:
        self.status_calls.append(service)
        script = self._scripts.get(service)
        if script:
            self.scripted_status_returns += 1
            return script.popleft()
        return self.current(service)

    def remove(self, service: ServiceRef, *, unit_path: Path | None = None) -> None:
        if unit_path is not None:
            unit_path.unlink(missing_ok=True)
        old_pid = self.current(service).pid
        self._states[service] = ProcessStatus(ServiceState.NOT_LOADED)
        self.calls.append(SupervisorCall("remove", service, unit_path=unit_path, old_pid=old_pid))

    def _start(self, service: ServiceRef, unit_path: Path | None) -> int:
        pid = self._next_pid
        self._next_pid += 1
        self._states[service] = ProcessStatus(ServiceState.RUNNING, pid)
        if self._on_start is not None:
            self._on_start(service, pid, unit_path)
        return self.current(service).pid or pid
