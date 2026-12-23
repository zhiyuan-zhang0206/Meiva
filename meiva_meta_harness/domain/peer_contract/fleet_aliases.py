# meiva:link meiva_meta_harness/domain/peer_contract/docs/peer-contract.md
"""Fleet aliases: what hosts say to each other to give one Agent one short number."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, TypeAdapter

from base.api_contracts.runtime_event import AgentAlias

type HostName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
type ClaimToken = Annotated[str, Field(min_length=1, max_length=200)]
type Aliases = dict[UUID7, AgentAlias]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Request(_Wire):
    # The asking Host: one that did not answer before is back when it asks.
    sender: HostName


class ReadAliases(_Request):
    kind: Literal["read"] = "read"


class ReserveAlias(_Request):
    """Hold `alias` for `agent` until the claim is settled, released or too old."""

    kind: Literal["reserve"] = "reserve"
    agent: UUID7
    alias: AgentAlias
    claim: ClaimToken


class ReleaseClaim(_Request):
    kind: Literal["release"] = "release"
    claim: ClaimToken


class RecordAliases(_Request):
    """Aliases that are settled: every host that hears of them keeps them."""

    kind: Literal["record"] = "record"
    aliases: Aliases


type FleetAliasRequest = Annotated[
    ReadAliases | ReserveAlias | ReleaseClaim | RecordAliases, Field(discriminator="kind")
]
FLEET_ALIAS_REQUEST: TypeAdapter[FleetAliasRequest] = TypeAdapter(FleetAliasRequest)


class FleetAliasReply(_Wire):
    """The answering host's settled and reserved aliases; `accepted` answers a reserve."""

    node: HostName
    # The Hosts the answering one is configured with, itself included.
    members: tuple[HostName, ...]
    settled: Aliases
    reserved: Aliases
    accepted: bool = True


def conflicts(held: Mapping[UUID, int], agent: UUID, alias: int) -> bool:
    """Whether `held` already gives `alias` to another Agent, or `agent` another alias."""
    return any((other == agent) != (number == alias) for other, number in held.items())


def alias_to_claim(agent: UUID, settled: Mapping[UUID, int], reserved: Mapping[UUID, int]) -> int:
    """The alias to reserve: the one `agent` last tried when still free, else the smallest free."""
    taken = set(settled.values())
    tried = reserved.get(agent)
    if tried is not None and tried not in taken:
        return tried
    taken |= set(reserved.values())
    candidate = 1
    while candidate in taken:
        candidate += 1
    return candidate
