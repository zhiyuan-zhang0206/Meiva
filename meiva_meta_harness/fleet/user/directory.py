"""Read agent identities from their home Hosts in the current request."""

import asyncio
from dataclasses import dataclass, replace
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentHome
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    HostDirectorySnapshot,
    find_agent,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.pull import pull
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
        return await pull(
            self.exchange,
            self.peer_nodes - {self.local_node},
            USER_DIRECTORY_PATH,
            PeerDirectoryRequest(ingress=self.local_node).wire(),
            HostDirectorySnapshot.model_validate_json,
            limit=MAX_USER_REPLY,
        )

    async def locate(self, agent: UUID) -> AgentHome | None:
        snapshot = await self.snapshot()
        rows = tuple(row for reply in snapshot.replies.values() for row in reply.agents)
        row = find_agent(rows, agent, snapshot.unavailable_hosts)
        return None if row is None else AgentHome(row.node)

    async def locate_for_read(self, agent: UUID, *, besides: str | None = None) -> AgentHome | None:
        """The first Host that says it runs `agent`, without waiting for the others.

        `besides` is a Host not to ask. For reads only: two Hosts claiming one Agent go unnoticed here, where `locate` refuses.
        """
        asked = [
            asyncio.create_task(replace(self, peer_nodes=frozenset({node})).snapshot())
            for node in self.peer_nodes - {self.local_node, besides}
        ]
        silent: list[str] = []
        try:
            for answered in asyncio.as_completed(asked):
                snapshot = await answered
                silent += snapshot.unavailable_hosts
                for reply in snapshot.replies.values():
                    if any(row.agent == agent for row in reply.agents):
                        return AgentHome(reply.node)
            # Nobody claimed it: unknown, unless some Host did not say.
            _ = find_agent((), agent, tuple(sorted(silent)))
            return None
        finally:
            for task in asked:
                _ = task.cancel()
            _ = await asyncio.gather(*asked, return_exceptions=True)
