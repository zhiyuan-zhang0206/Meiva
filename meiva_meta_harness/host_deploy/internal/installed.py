"""Which services of one Host home are installed on this computer.

The installed definitions say it themselves: every one runs a launch script of its home and names
that home. Nothing is derived from `host.json`, which may have been edited since, and nothing is
kept beside the definitions. What does not name the home belongs to someone else and is never
stopped, replaced or removed, whatever its label is.
"""

from __future__ import annotations

import plistlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from xml.parsers.expat import ExpatError

from pydantic import TypeAdapter

from base.host.system.launchd import launcher_prefix_length
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessSupervisor,
    ServiceRef,
    ServiceState,
    UnitSpec,
)

type Definition = Mapping[str, object]

NODE_ENTRY: Final = "node_entry.py"
WEB_ENTRY: Final = "web_entry.py"
_DEFINITION: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])
_ARGUMENTS: TypeAdapter[list[str]] = TypeAdapter(list[str])


def parse_definition(raw: bytes) -> Definition:
    """The content of a plist. Two files that say the same are equal, however they are written."""
    try:
        return _DEFINITION.validate_python(plistlib.loads(raw))
    except (ExpatError, LookupError, ValueError, TypeError, AttributeError):
        raise ValueError("it is not a property list of a service") from None


def _program_arguments(definition: Definition) -> tuple[str, ...]:
    try:
        return tuple(_ARGUMENTS.validate_python(definition.get("ProgramArguments"), strict=True))
    except ValueError:
        return ()


def service_arguments(definition: Definition) -> tuple[str, ...]:
    argv = _program_arguments(definition)
    return argv[launcher_prefix_length(argv) :]


def uses_permissions_launcher(raw: bytes) -> bool:
    return launcher_prefix_length(_program_arguments(parse_definition(raw))) != 0


def service_kind(definition: Definition, home: Path) -> str | None:
    """`host`, `web` or the name of a sidecar; None for a service that is not of `home`.

    meiva-root reads by this what releases older and newer than itself installed: how a definition
    names its launch script, its home and its sidecar cannot change.
    """
    match service_arguments(definition):
        case (_, script, "--home", named, *rest) if (
            Path(script).parent.resolve() == home.resolve() / "bin"
            and Path(named).resolve() == home.resolve()
        ):
            pass
        case _:
            return None
    if Path(script).name == WEB_ENTRY:
        return "web"
    if Path(script).name != NODE_ENTRY:
        return None
    if rest[:1] != ["--module"]:
        return "host"
    return str(definition.get("Label")).rpartition(".sidecar.")[2] or None


@dataclass(frozen=True, slots=True)
class InstalledService:
    kind: str
    service: ServiceRef
    path: Path
    definition: Definition


@dataclass(frozen=True, slots=True)
class InstalledServices:
    services: tuple[InstalledService, ...]
    """The Host first, then the web server, then the sidecars. An interrupted change of the Host's
    label can leave two Hosts."""
    unreadable: tuple[ServiceRef, ...]
    """Definitions that say nothing: whether they are of this home is unknown."""

    def hosts(self) -> tuple[InstalledService, ...]:
        return tuple(one for one in self.services if one.kind == "host")


def find_installed(agents_dir: Path, home: Path, *, uid: int) -> InstalledServices:
    found: list[InstalledService] = []
    unreadable: list[ServiceRef] = []
    for path in sorted(agents_dir.glob("*.plist")):
        service = ServiceRef(path.stem, uid)
        try:
            definition = parse_definition(path.read_bytes())
        except (OSError, ValueError):
            unreadable.append(service)
            continue
        kind = service_kind(definition, home)
        if kind is not None and definition.get("Label") == path.stem:
            found.append(InstalledService(kind, service, path, definition))
    found.sort(key=lambda one: (one.kind != "host", one.kind != "web", one.service.label))
    return InstalledServices(tuple(found), tuple(unreadable))


def require_free_labels(
    units: Iterable[UnitSpec], installed: InstalledServices, supervisor: ProcessSupervisor
) -> None:
    """Refuse a label that a service of someone else has: installing would replace that service."""
    own = {one.service for one in installed.services}
    taken = [
        unit.service.label
        for unit in units
        if unit.service not in own
        and (
            unit.path.exists()
            or unit.path.is_symlink()
            or supervisor.status(unit.service).state is not ServiceState.NOT_LOADED
        )
    ]
    if taken:
        raise RuntimeError(
            f"{', '.join(taken)}: a service that is not of this Host home has this label. Give "
            "another label in host.json, or remove that service"
        )


__all__ = [
    "NODE_ENTRY",
    "WEB_ENTRY",
    "Definition",
    "InstalledService",
    "InstalledServices",
    "find_installed",
    "parse_definition",
    "require_free_labels",
    "service_arguments",
    "service_kind",
    "uses_permissions_launcher",
]
