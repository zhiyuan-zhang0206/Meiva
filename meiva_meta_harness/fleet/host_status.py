from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Error as SQLiteError

from pydantic import BaseModel, ConfigDict

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.status import (
    SubscriptionBalance,
    SubscriptionProvider,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    PeerBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.status_contracts import (
    HostStatusAck,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.fleet.pull import PULL_TIMEOUT_S, pull
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import PeerRead

HOST_STATUS_PEER_PATH = "/host-local/status-peer"
HOST_BALANCES_PEER_PATH = "/host-local/balances-peer"
HOST_STATUS_PACKET_LIMIT = 2_048
_BALANCES_REPLY_MAX = 32_768
type _Answer = tuple[int, bytes, str]
_JSON = "application/json"


class HostStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    """Status and balance reads use the listener's cluster bearer gate."""


def _error(status: int, message: str) -> _Answer:
    return status, PeerErrorReply(error=message).model_dump_json().encode("utf-8"), _JSON


@dataclass(frozen=True, slots=True)
class HostStatusPeer:
    node: str
    endpoints: frozenset[str]
    exchange: AgentMessagePeerExchange
    clock: Callable[[], datetime]
    local_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple
    harnesses: tuple[Harness, ...] = ()

    def routes(self) -> tuple[PeerRoute, ...]:
        return (
            PeerRoute(HOST_STATUS_PEER_PATH, self.receive, HOST_STATUS_PACKET_LIMIT),
            PeerRoute(HOST_BALANCES_PEER_PATH, self.receive_balances, HOST_STATUS_PACKET_LIMIT),
        )

    def _refusal(self, raw: bytes) -> _Answer | None:
        try:
            _ = HostStatusRequest.model_validate_json(raw)
        except ValueError:
            return _error(400, "invalid host status request")
        return None

    async def observations(self, nodes: frozenset[str]) -> PeerRead[HostStatusAck]:
        return await pull(
            self.exchange,
            nodes,
            HOST_STATUS_PEER_PATH,
            b"{}",
            HostStatusAck.model_validate_json,
            limit=HOST_STATUS_PACKET_LIMIT,
        )

    async def balances(self, nodes: frozenset[str]) -> PeerRead[PeerBalances]:
        return await pull(
            self.exchange,
            nodes,
            HOST_BALANCES_PEER_PATH,
            b"{}",
            PeerBalances.model_validate_json,
            limit=_BALANCES_REPLY_MAX,
        )

    async def should_skip_probe(self, provider: SubscriptionProvider, account: str) -> bool:
        if provider == "claude":
            return False
        preferred = frozenset(node for node in self.endpoints if node < self.node)
        if not preferred:
            return False
        snapshot = await self.balances(preferred)
        now = self.clock()
        return any(
            entry.provider == provider and entry.account == account and entry.is_recent_at(now)
            for reply in snapshot.replies.values()
            for entry in reply.entries
        )

    async def receive(self, raw: bytes) -> _Answer:
        refusal = self._refusal(raw)
        if refusal is not None:
            return refusal
        return (
            200,
            HostStatusAck(ok=True, node=self.node, harnesses=self.harnesses)
            .model_dump_json()
            .encode("utf-8"),
            _JSON,
        )

    async def receive_balances(self, raw: bytes) -> _Answer:
        refusal = self._refusal(raw)
        if refusal is not None:
            return refusal
        try:
            async with asyncio.timeout(PULL_TIMEOUT_S):
                entries = await asyncio.to_thread(self.local_balances)
        except (OSError, SQLiteError, TimeoutError):
            return _error(503, "subscription balances are unavailable")
        result = PeerBalances(
            node=self.node, observed_at=self.clock(), entries=entries, unavailable_hosts=()
        )
        return 200, result.model_dump_json().encode(), _JSON
