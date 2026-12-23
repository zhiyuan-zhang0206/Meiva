"""Read agent identities from their home Hosts in the current request."""

import asyncio
from dataclasses import dataclass
from uuid import UUID

from base.api_contracts.host.agent_roster import RosterAgent
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentHome
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    HostDirectorySnapshot,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import ask_all, ask_owner, find_owner
from meiva_meta_harness.fleet.user.user_wire import (
    MAX_USER_REPLY,
    USER_DIRECTORY_PATH,
    PeerDirectoryRequest,
)
from meiva_meta_harness.host.net.read_snapshot import PeerRead


@dataclass(frozen=True, slots=True)
class PeerDirectory:
    exchange: AgentMessagePeerExchange
    local_node: str
    peer_nodes: frozenset[str]

    async def snapshot(self) -> PeerRead[HostDirectorySnapshot]:
        return await ask_all(
            self.exchange,
            self.peer_nodes - {self.local_node},
            USER_DIRECTORY_PATH,
            PeerDirectoryRequest(ingress=self.local_node).wire(),
            HostDirectorySnapshot.model_validate_json,
            limit=MAX_USER_REPLY,
        )

    async def find(self, target: UUID | int) -> RosterAgent | None:
        request = PeerDirectoryRequest(ingress=self.local_node, target=target).wire()

        async def claim(host: str) -> RosterAgent | None:
            raw = await ask_owner(
                self.exchange, host, USER_DIRECTORY_PATH, request, limit=MAX_USER_REPLY
            )
            reply = await asyncio.to_thread(HostDirectorySnapshot.model_validate_json, raw)
            if reply.node != host:
                raise ValueError("returned a different Host identity")
            return next(iter(reply.agents), None)

        return await find_owner(self.peer_nodes - {self.local_node}, claim)

    async def locate(self, agent: UUID) -> AgentHome | None:
        row = await self.find(agent)
        return None if row is None else AgentHome(row.node)
