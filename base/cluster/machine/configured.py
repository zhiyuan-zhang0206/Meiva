# meiva:note
# Configuration-backed machine identity owner for composition roots.
# meiva:link base/cluster/machine/docs/machine.md

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Protocol

from base.cluster.machine.identity import (
    MachineRoles,
    Unset,
    roles_from_flags,
    roles_from_input,
    validate_machine_name,
)
from base.config import ConfigBoot

__all__ = ["ConfiguredMachineIdentity", "MachineFields"]

_UNSET = Unset.TOKEN


# meiva:note
# The machine fields of a root's `GeneralSettings` this owner reads. Stated here as a Protocol so
# importing the owner does not build the settings model stack.
class MachineFields(Protocol):
    @property
    def machine_name(self) -> str: ...
    @property
    def machine_serve_gateway(self) -> bool | None: ...
    @property
    def machine_serve_agent_runner(self) -> bool | None: ...
    @property
    def machine_serve_observability_station(self) -> bool | None: ...
    @property
    def machine_host(self) -> str: ...
    @property
    def machine_description(self) -> str: ...


# meiva:note
# Explicitly owned machine identity resource backed by a root's `GeneralSettings` (or, until its
# last root moves, a `ConfigBoot`).
# Construction reads no configuration fields; each field resolves lazily on first read
# and caches independently. reset() clears only this owner's cached/overridden fields.
class ConfiguredMachineIdentity:
    def __init__(self, source: ConfigBoot | MachineFields | Callable[[], MachineFields]) -> None:
        self._source = source
        self._name: str | None = None
        self._role: MachineRoles | None = None
        self._description: str | None = None
        self._description_resolved: bool = False
        self._host: str | None = None

    # meiva:note
    # Each source is consulted only at a field's first read, so constructing this owner reads
    # nothing: a `ConfigBoot` through its view, a factory (a root that boots its environment
    # lazily) by calling it, a `GeneralSettings` (any `MachineFields`) directly.
    def _general(self) -> MachineFields:
        source = self._source
        if isinstance(source, ConfigBoot):
            return source.view.general
        return source() if callable(source) else source

    def name(self) -> str:
        if self._name is None:
            self._name = validate_machine_name(self._general().machine_name)
        return self._name

    def role(self) -> MachineRoles:
        if self._role is None:
            self._role = roles_from_flags(
                serve_gateway=bool(self._general().machine_serve_gateway),
                serve_agent_runner=bool(self._general().machine_serve_agent_runner),
                serve_observability_station=bool(
                    self._general().machine_serve_observability_station
                ),
            )
        return self._role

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
        role: str | Iterable[str] | Unset = _UNSET,
        description: str | Unset | None = _UNSET,
        host: str | Unset = _UNSET,
    ) -> None:
        if name is not _UNSET:
            self._name = name
        if role is not _UNSET:
            self._role = roles_from_input(role)
        if description is not _UNSET:
            self._description = description
            self._description_resolved = True
        if host is not _UNSET:
            self._host = host

    def reset(self) -> None:
        self._name = None
        self._role = None
        self._description = None
        self._description_resolved = False
        self._host = None
