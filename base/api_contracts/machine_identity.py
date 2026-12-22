from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Protocol

__all__ = [
    "MachineFacts",
    "MachineIdentityReader",
    "MachineNameMissing",
    "Unset",
    "validate_machine_name",
]


# meiva:note
# `MEIVA_MACHINE_NAME` is not set — multi-machine setup is incomplete.
class MachineNameMissing(RuntimeError):  # noqa: N818
    pass


class Unset(enum.Enum):
    TOKEN = enum.auto()


_UNSET = Unset.TOKEN


# meiva:note
# The read-only machine identity contract shared by an owned configuration reader and frozen
# declared facts. Mutation belongs only to the configuration owner, never to this boundary.
class MachineIdentityReader(Protocol):
    def name(self) -> str: ...

    def host(self) -> str: ...

    def description(self) -> str | None: ...


# meiva:note
# A machine identity built from facts, without readers, a cache or mutation operations. A missing
# name is an explicit fact: only reading it raises `MachineNameMissing`.
@dataclass(frozen=True)
class MachineFacts:
    _name: str
    _host: str
    _description: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "_name", self._name.strip())
        object.__setattr__(self, "_host", self._host.strip() or "localhost")
        description = self._description.strip() if self._description else None
        object.__setattr__(self, "_description", description or None)

    @classmethod
    def of(
        cls,
        *,
        name: str,
        host: str = "localhost",
        description: str | None = None,
    ) -> MachineFacts:
        return cls(name, host, description)

    @classmethod
    def capture(
        cls,
        identity: MachineIdentityReader,
        *,
        name: str | Unset = _UNSET,
        host: str | Unset = _UNSET,
        description: str | Unset | None = _UNSET,
    ) -> MachineFacts:
        if isinstance(name, Unset):
            try:
                name = identity.name()
            except MachineNameMissing:
                name = ""
        return cls.of(
            name=name,
            host=identity.host() if isinstance(host, Unset) else host,
            description=identity.description() if isinstance(description, Unset) else description,
        )

    def replaced(
        self,
        *,
        name: str | Unset = _UNSET,
        host: str | Unset = _UNSET,
        description: str | Unset | None = _UNSET,
    ) -> MachineFacts:
        return type(self).of(
            name=self._name if isinstance(name, Unset) else name,
            host=self._host if isinstance(host, Unset) else host,
            description=self._description if isinstance(description, Unset) else description,
        )

    def name(self) -> str:
        return validate_machine_name(self._name)

    def host(self) -> str:
        return self._host

    def description(self) -> str | None:
        return self._description


# meiva:note
# Normalize a configured name and reject an uninitialized machine.
def validate_machine_name(value: str) -> str:
    env = value.strip()
    if env:
        return env
    raise MachineNameMissing(
        "host name not set — set `node` in the host's host.json (e.g. host-a / host-b)."
    )
