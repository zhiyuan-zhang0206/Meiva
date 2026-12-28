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

from .config import rule
from .internal.installed import (
    Definition,
    parse_definition,
    service_kind,
)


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
