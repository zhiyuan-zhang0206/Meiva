"""Reserved systemd implementation of the `ProcessSupervisor` port.

There is no Linux host yet. Every operation fails loudly so selecting this implementation can
never fall back to launchd or silently report success.
"""

from __future__ import annotations

from pathlib import Path

from meiva_meta_harness.host.system.process_supervisor import (
    PhaseScope,
    ProcessStatus,
    ServiceRef,
    UnitSpec,
    no_phase,
)

SYSTEMD_NOT_IMPLEMENTED = (
    "systemd supervision is not implemented yet: on Linux, run the Host process yourself "
    "(QUICKSTART.md, Step 4)"
)


class SystemdSupervisor:
    """Reserved Linux `ProcessSupervisor`; every port method raises `NotImplementedError`."""

    def install(
        self,
        unit: UnitSpec,
        *,
        start: bool = False,
        replace_loaded: bool = True,
    ) -> None:
        del unit, start, replace_loaded
        raise NotImplementedError(SYSTEMD_NOT_IMPLEMENTED)

    def start(
        self,
        service: ServiceRef,
        *,
        unit_path: Path | None = None,
        phase: PhaseScope = no_phase,
    ) -> None:
        del service, unit_path, phase
        raise NotImplementedError(SYSTEMD_NOT_IMPLEMENTED)

    def stop(self, service: ServiceRef, *, timeout_s: float) -> None:
        del service, timeout_s
        raise NotImplementedError(SYSTEMD_NOT_IMPLEMENTED)

    def restart(
        self,
        service: ServiceRef,
        *,
        timeout_s: float,
        unit_path: Path | None = None,
        phase: PhaseScope = no_phase,
    ) -> None:
        del service, timeout_s, unit_path, phase
        raise NotImplementedError(SYSTEMD_NOT_IMPLEMENTED)

    def reload(
        self,
        service: ServiceRef,
        *,
        unit_path: Path,
        timeout_s: float,
        phase: PhaseScope = no_phase,
    ) -> int | None:
        del service, unit_path, timeout_s, phase
        raise NotImplementedError(SYSTEMD_NOT_IMPLEMENTED)

    def status(self, service: ServiceRef) -> ProcessStatus:
        del service
        raise NotImplementedError(SYSTEMD_NOT_IMPLEMENTED)

    def remove(self, service: ServiceRef, *, unit_path: Path | None = None) -> None:
        del service, unit_path
        raise NotImplementedError(SYSTEMD_NOT_IMPLEMENTED)
