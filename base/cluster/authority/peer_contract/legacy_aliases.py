from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict

from base.api_contracts.runtime_event import LegacyAgentAlias as LegacyAgentAlias

from .trust import PeerContractError


class LegacyAliasEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    alias: LegacyAgentAlias
    agent: UUID7


@dataclass(frozen=True, slots=True)
class LegacyAgentAliases:
    by_alias: Mapping[int, UUID]
    by_agent: Mapping[UUID, int]


def index_legacy_aliases(entries: Iterable[LegacyAliasEntry]) -> LegacyAgentAliases:
    items = tuple(entries)
    by_alias = {entry.alias: entry.agent for entry in items}
    by_agent = {entry.agent: entry.alias for entry in items}
    if len(items) != len(by_alias) or len(items) != len(by_agent):
        raise PeerContractError("legacy Agent aliases must map aliases and UUIDs one to one")
    return LegacyAgentAliases(
        by_alias=MappingProxyType(by_alias),
        by_agent=MappingProxyType(by_agent),
    )
