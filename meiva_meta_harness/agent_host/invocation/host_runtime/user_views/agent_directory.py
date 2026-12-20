from collections.abc import Sequence
from typing import Protocol, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveNodeID
from base.api_contracts.host.agent_roster import RosterAgent
from meiva_meta_harness.cluster.authority.peer_contract.trust import canonical_json
from meiva_meta_harness.host.net.read_snapshot import PeerRead


class AmbiguousAgentAliasError(ValueError):
    def __init__(self, alias: int, candidates: Sequence[str]) -> None:
        self.alias = alias
        self.candidates = tuple(sorted(candidates))
        super().__init__(
            f"Alias {alias} is ambiguous across multiple agents: {', '.join(self.candidates)}; address by UUID."
        )


class DirectoryUnavailableError(ConnectionError):
    """A missing answer prevents a conclusive directory lookup."""


def find_agent(
    rows: tuple[RosterAgent, ...],
    target: UUID | int,
    unavailable_hosts: tuple[str, ...],
) -> RosterAgent | None:
    matches = tuple(
        row for row in rows if (row.agent if isinstance(target, UUID) else row.alias) == target
    )
    if len(matches) > 1:
        identities = sorted({str(row.agent) for row in matches})
        if isinstance(target, int) and len(identities) > 1:
            raise AmbiguousAgentAliasError(target, identities)
        raise DirectoryUnavailableError("Multiple Hosts claim the same Agent")
    if not matches and unavailable_hosts:
        raise DirectoryUnavailableError(f"Unavailable hosts: {', '.join(unavailable_hosts)}")
    return next(iter(matches), None)


class HostDirectorySnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    node: LiveNodeID
    agents: tuple[RosterAgent, ...]

    @model_validator(mode="after")
    def own_agents(self) -> Self:
        for row in self.agents:
            _ = Harness(row.harness)
        if any(row.node != self.node for row in self.agents):
            raise ValueError("Directory agent belongs to another Host")
        if len({row.agent for row in self.agents}) != len(self.agents):
            raise ValueError("Directory contains duplicate Agents")
        return self

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class ReadPeerDirectory(Protocol):
    async def snapshot(self) -> PeerRead[HostDirectorySnapshot]: ...
