"""Read agent identities from their home Hosts in the current request."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from base.api_contracts.agent_roster import RosterAgent
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentHome
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from ...peer_pull import PeerRead, pull
from .user_wire import MAX_USER_REPLY, USER_DIRECTORY_PATH, PeerDirectoryReply, PeerDirectoryRequest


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


class ReadPeerDirectory(Protocol):
    async def snapshot(self) -> PeerRead[PeerDirectoryReply]: ...


@dataclass(frozen=True, slots=True)
class PeerDirectory:
    exchange: AgentMessagePeerExchange
    local_node: str
    peer_nodes: frozenset[str]

    async def snapshot(self) -> PeerRead[PeerDirectoryReply]:
        return await pull(
            self.exchange,
            self.peer_nodes - {self.local_node},
            USER_DIRECTORY_PATH,
            PeerDirectoryRequest(ingress=self.local_node).wire(),
            PeerDirectoryReply.model_validate_json,
            limit=MAX_USER_REPLY,
        )

    async def locate(self, agent: UUID) -> AgentHome | None:
        snapshot = await self.snapshot()
        rows = tuple(row for reply in snapshot.replies.values() for row in reply.agents)
        row = find_agent(rows, agent, snapshot.unavailable_hosts)
        return None if row is None else AgentHome(row.node)
