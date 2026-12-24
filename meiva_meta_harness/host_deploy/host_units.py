"""What a release puts on this host to run: the service definitions and their launch scripts.

The release that is about to run makes them, with its own code and from the `host.json` of that
moment. Staging asks for them as a check, activation and every start to install them; there is no
other place where they are made. Without a unit for the Host nothing is changed. Another service whose
unit cannot be made is left as it is and named as degraded.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from meiva_meta_harness.host.system.process_supervisor import (
    ProcessSupervisor,
    ServiceRef,
    UnitSpec,
)

from .beside_core import BesideCore
from .contracts import HostLayout
from .fs_ops import write_bytes_atomic

_STOP_TIMEOUT_S = 60.0


class RenderedUnit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    kind: str
    label: str
    plist: str


class HostUnits(BaseModel):
    """The root that reads this may run an older release than the one that wrote it: a field may be
    added here, none may change its meaning."""

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    units: tuple[RenderedUnit, ...]
    # The scripts in `<host home>/bin` that the units run, by name.
    launchers: dict[str, str]
    # Why the unit of a kind could not be made. Never the Host: without it there is no result.
    problems: dict[str, str]

    def problem_lines(self) -> tuple[str, ...]:
        return tuple(f"{kind}: {reason}" for kind, reason in self.problems.items())

    def specs(self, agents_dir: Path, *, uid: int) -> dict[str, UnitSpec]:
        return {
            unit.kind: UnitSpec(
                ServiceRef(unit.label, uid),
                agents_dir / f"{unit.label}.plist",
                unit.plist.encode(),
            )
            for unit in self.units
        }

    def install_launchers(self, layout: HostLayout) -> None:
        for name, text in self.launchers.items():
            path, data = layout.bin_dir / name, text.encode()
            if not path.is_file() or path.read_bytes() != data:
                write_bytes_atomic(path, data, mode=0o755)


def remove_replaced(
    installed: Mapping[str, str],
    units: HostUnits,
    *,
    agents_dir: Path,
    uid: int,
    supervisor: ProcessSupervisor,
    beside: BesideCore,
) -> list[str]:
    """Stop and remove every installed service, given as kind and label, that `units` no longer has.
    One whose unit could not be made stays."""
    labels = {unit.label for unit in units.units}
    removed: list[str] = []
    for kind, label in installed.items():
        if label in labels or kind in units.problems:
            continue
        service = ServiceRef(label, uid)
        with beside.step(f"removing {kind}"):
            supervisor.stop(service, timeout_s=_STOP_TIMEOUT_S)
            supervisor.remove(service, unit_path=agents_dir / f"{label}.plist")
            removed.append(kind)
    return removed
