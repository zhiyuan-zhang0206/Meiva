import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentHome
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from .operator_wire import (
    MAX_OPERATOR_REPLY,
    OPERATOR_DIRECTORY_PATH,
    PeerDirectoryReply,
    PeerDirectoryRequest,
)

_DIRECTORY_TIMEOUT_S = 5.0


@dataclass(slots=True)
class PeerDirectory:
    """Which peer hosts an Agent, as each peer reports for the Agents it hosts itself.

    No node keeps a signed placement for another node's Agent. A miss asks every peer at
    `/host-local/operator-peer-directory` and remembers the answers; a caller forgets an entry
    when its host refuses or cannot be reached, so the next call asks again. A miss for an Agent
    no peer reports asks again only after `retry_after_s`.
    """

    exchange: AgentMessagePeerExchange
    local_node: str
    peer_nodes: frozenset[str]
    retry_after_s: float = 2.0
    monotonic: Callable[[], float] = time.monotonic
    homes: dict[UUID, AgentHome] = field(default_factory=dict[UUID, AgentHome])
    _refreshing: asyncio.Lock = field(default_factory=asyncio.Lock)
    _refreshed_at: float | None = None

    async def locate(self, agent: UUID) -> AgentHome | None:
        home = self.homes.get(agent)
        if home is not None:
            return home
        async with self._refreshing:
            home = self.homes.get(agent)
            if home is not None:
                return home
            last = self._refreshed_at
            if last is None or self.monotonic() - last >= self.retry_after_s:
                _ = await self._refresh_locked()
        return self.homes.get(agent)

    def forget(self, agent: UUID) -> None:
        _ = self.homes.pop(agent, None)

    async def refresh(self) -> set[str]:
        """Ask every peer which Agents it hosts; returns the peers that did not answer."""
        async with self._refreshing:
            return await self._refresh_locked()

    async def _refresh_locked(self) -> set[str]:
        failed: set[str] = set()
        request = PeerDirectoryRequest(ingress=self.local_node).wire()

        async def ask(node: str) -> None:
            try:
                async with asyncio.timeout(_DIRECTORY_TIMEOUT_S):
                    raw = await self.exchange.post_peer(
                        node, OPERATOR_DIRECTORY_PATH, request, limit=MAX_OPERATOR_REPLY
                    )
                reply = PeerDirectoryReply.model_validate_json(raw)
            except (OSError, ValueError, TimeoutError):
                failed.add(node)
                return
            if reply.node != node:
                failed.add(node)
                return
            for stale in [a for a, home in self.homes.items() if home.node == node]:
                del self.homes[stale]
            for hosted in reply.agents:
                self.homes[hosted.agent] = AgentHome(node, hosted.generation)

        async with asyncio.TaskGroup() as tasks:
            for node in sorted(self.peer_nodes - {self.local_node}):
                _ = tasks.create_task(ask(node))
        self._refreshed_at = self.monotonic()
        return failed
