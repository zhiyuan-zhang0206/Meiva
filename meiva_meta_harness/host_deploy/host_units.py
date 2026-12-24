"""What a release puts on this host to run: the service definitions and their launch scripts.

The release that is about to run makes them, with its own code and from the `host.json` of that
moment. Staging asks for them as a check, activation and every start to install them; there is no
other place where they are made. An answer without exactly one Host is no answer, and nothing is
changed. Another service whose unit cannot be made is left as it is and named as degraded.
"""

from __future__ import annotations

from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from meiva_meta_harness.host.system.process_supervisor import (
    ProcessSupervisor,
    ServiceRef,
    UnitSpec,
)

from .beside_core import BesideCore
from .config import rule
from .contracts import HostLayout
from .fs_ops import write_bytes_atomic
from .installed import (
    Definition,
    InstalledService,
    InstalledServices,
    parse_definition,
    service_kind,
)

_STOP_TIMEOUT_S = 60.0


class RenderedUnit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    kind: str
    label: str
    plist: str

    @model_validator(mode="after")
    def _names_its_label(self) -> Self:
        if self.definition().get("Label") != self.label:
            raise rule("the definition is for another label")
        return self

    def definition(self) -> Definition:
        return parse_definition(self.plist.encode())


class HostUnits(BaseModel):
    """The root that reads this may run an older release than the one that wrote it: a field may be
    added here, none may change its meaning."""

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    units: tuple[RenderedUnit, ...]
    # The scripts in `<host home>/bin` that the units run, by name.
    launchers: dict[str, str]
    # Why the unit of a kind could not be made. Never the Host: without it there is no result.
    problems: dict[str, str]

    @model_validator(mode="after")
    def _has_one_host(self) -> Self:
        kinds = [unit.kind for unit in self.units]
        if kinds.count("host") != 1:
            raise rule("there must be exactly one Host")
        if len(set(kinds)) != len(kinds) or len({unit.label for unit in self.units}) != len(kinds):
            raise rule("two services have the same kind or the same label")
        return self

    def require_of_home(self, home: Path) -> None:
        """Every definition must be one by which its service is found again once it is installed."""
        strangers = [
            unit.kind for unit in self.units if service_kind(unit.definition(), home) != unit.kind
        ]
        if strangers:
            raise ValueError(f"{', '.join(strangers)}: the definition does not run from {home}")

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
    installed: InstalledServices,
    units: HostUnits,
    *,
    supervisor: ProcessSupervisor,
    beside: BesideCore,
) -> list[str]:
    """Stop and remove every installed service that `units` no longer has. One whose unit could not
    be made stays. A Host that does not go raises: two must never run beside each other."""
    labels = {unit.label for unit in units.units}
    removed: list[str] = []

    def remove(one: InstalledService) -> None:
        supervisor.stop(one.service, timeout_s=_STOP_TIMEOUT_S)
        supervisor.remove(one.service, unit_path=one.path)
        removed.append(one.kind)

    for one in installed.services:
        if one.service.label in labels or one.kind in units.problems:
            continue
        if one.kind == "host":
            remove(one)
            continue
        with beside.step(f"removing {one.kind}"):
            remove(one)
    return removed
