"""`ProcessSupervisor`: the port that installs and controls supervised host services.

A component that writes a service definition or starts, stops, restarts, queries or removes a
supervised service takes `supervisor: ProcessSupervisor` as a required argument. The composition
root passes the host's implementation (`LaunchdSupervisor` on macOS today); a test passes
`FakeProcessSupervisor` from `meiva_meta_harness/host/system/tests/fake_process_supervisor.py`.

The service is named by its label in the user's service domain. On macOS that domain is
`gui/<uid>`, so `ServiceRef(label, uid)` is exactly `launchctl gui/<uid>/<label>` without baking
launchd's command spelling into the callers. `UnitSpec` is the rendered unit definition to write
or replace at its installed path.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol


class ServiceState(StrEnum):
    """What a supervisor query established about one service."""

    RUNNING = "running"
    STOPPED = "stopped"
    NOT_LOADED = "not_loaded"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ServiceRef:
    """The service label and the user id whose service domain owns it."""

    label: str
    uid: int


@dataclass(frozen=True, slots=True)
class ProcessStatus:
    """The result of one service query; `pid` is present only while it is running."""

    state: ServiceState
    pid: int | None = None

    def __post_init__(self) -> None:
        if self.state is ServiceState.RUNNING and (self.pid is None or self.pid <= 0):
            raise ValueError("a running service status carries a positive pid")
        if self.state is not ServiceState.RUNNING and self.pid is not None:
            raise ValueError("only a running service status carries a pid")


@dataclass(frozen=True, slots=True)
class UnitSpec:
    """One rendered unit definition to install or replace at `path`."""

    service: ServiceRef
    path: Path
    content: bytes
    mode: int = 0o600


PhaseScope = Callable[[str], AbstractContextManager[object]]


def no_phase(_name: str) -> AbstractContextManager[object]:
    return nullcontext()


class ProcessSupervisor(Protocol):
    """The lifecycle operations `host_deploy` needs from the platform's service manager."""

    def install(
        self,
        unit: UnitSpec,
        *,
        start: bool = False,
        replace_loaded: bool = True,
    ) -> None:
        """Write or replace `unit.path`, and optionally load it after replacing any loaded job."""
        ...

    def start(
        self,
        service: ServiceRef,
        *,
        unit_path: Path | None = None,
        phase: PhaseScope = no_phase,
    ) -> None:
        """Ensure `service` is loaded and running, without restarting a running process."""
        ...

    def stop(self, service: ServiceRef, *, timeout_s: float) -> None:
        """Unload `service` and wait for its process to exit within `timeout_s`."""
        ...

    def restart(
        self,
        service: ServiceRef,
        *,
        timeout_s: float,
        unit_path: Path | None = None,
        phase: PhaseScope = no_phase,
    ) -> None:
        """Gracefully restart `service`, bootstrapping from `unit_path` when it is not loaded."""
        ...

    def reload(
        self,
        service: ServiceRef,
        *,
        unit_path: Path,
        timeout_s: float,
        phase: PhaseScope = no_phase,
    ) -> int | None:
        """Unload `service`, wait for its old process, load `unit_path`, and return the old pid."""
        ...

    def status(self, service: ServiceRef) -> ProcessStatus:
        """Query whether `service` is loaded/running and its pid when known."""
        ...

    def remove(self, service: ServiceRef, *, unit_path: Path | None = None) -> None:
        """Remove `unit_path` when one is named, then unload `service`."""
        ...
