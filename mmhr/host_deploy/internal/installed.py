"""Identify what service a rendered unit runs from its launch script and Host home."""

from __future__ import annotations

import plistlib
from collections.abc import Mapping
from pathlib import Path
from typing import Final
from xml.parsers.expat import ExpatError

from pydantic import TypeAdapter

from base.host.system.launchd import launcher_prefix_length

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


def service_kind(definition: Definition, home: Path) -> str | None:
    """`host`, `web` or the name of a sidecar; None for a service that is not of `home`.

    The names of the launch script, home and sidecar also let the resident root recognize units
    installed by an older release.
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


__all__ = [
    "NODE_ENTRY",
    "WEB_ENTRY",
    "Definition",
    "parse_definition",
    "service_arguments",
    "service_kind",
]
