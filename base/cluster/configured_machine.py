# meiva:note
# Configuration-backed machine identity owner for composition roots.
# meiva:link base/cluster/docs/machine.md

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from base.api_contracts.runtime.machine_identity import (
    Unset,
    validate_machine_name,
)

__all__ = ["ConfiguredMachineIdentity", "MachineFields"]

_UNSET = Unset.TOKEN


# meiva:note
# The machine fields of a root's `GeneralSettings` this owner reads. Stated here as a Protocol so
# importing the owner does not build the settings model stack.
class MachineFields(Protocol):
    @property
    def machine_name(self) -> str: ...
    @property
    def machine_host(self) -> str: ...
    @property
    def machine_description(self) -> str: ...


# meiva:note
# Explicitly owned machine identity resource backed by a root's machine facts.
# Construction reads no configuration fields; each field resolves lazily on first read
# and caches independently. reset() clears only this owner's cached/overridden fields.
class ConfiguredMachineIdentity:
    def __init__(self, source: MachineFields | Callable[[], MachineFields]) -> None:
        self._source = source
        self._name: str | None = None
        self._description: str | None = None
        self._description_resolved: bool = False
        self._host: str | None = None

    # meiva:note
    # Each source is consulted only at a field's first read, so constructing this owner reads
    # nothing: a factory (a root that reads its host.json lazily) by calling it, or any
    # `MachineFields` value directly.
    def _general(self) -> MachineFields:
        source = self._source
        return source() if callable(source) else source

    def name(self) -> str:
        if self._name is None:
            self._name = validate_machine_name(self._general().machine_name)
        return self._name

    def host(self) -> str:
        if self._host is None:
            host: str = self._general().machine_host
            self._host = host.strip() or "localhost"
        return self._host

    def description(self) -> str | None:
        if not self._description_resolved:
            description: str = self._general().machine_description
            self._description = description.strip() or None if description else None
            self._description_resolved = True
        return self._description

    def set(
        self,
        *,
        name: str | Unset = _UNSET,
        description: str | Unset | None = _UNSET,
        host: str | Unset = _UNSET,
    ) -> None:
        if name is not _UNSET:
            self._name = name
        if description is not _UNSET:
            self._description = description
            self._description_resolved = True
        if host is not _UNSET:
            self._host = host

    def reset(self) -> None:
        self._name = None
        self._description = None
        self._description_resolved = False
        self._host = None
