from __future__ import annotations

import asyncio
import hashlib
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
from meiva_meta_harness.fleet.ask import PULL_TIMEOUT_S, ask_all
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import PeerRead

HOST_STATUS_PEER_PATH = "/host-local/status-peer"
HOST_BALANCES_PEER_PATH = "/host-local/balances-peer"
HOST_STATUS_PACKET_LIMIT = 2_048
_BALANCES_REPLY_MAX = 32_768
PROBE_RANK_STEP_S = 15.0
PROBE_JITTER_MAX_S = 30.0
type _Answer = tuple[int, bytes, str]
_JSON = "application/json"


def _ordered_probe_hosts(
    node: str,
    endpoints: frozenset[str],
    preferred_probe_hosts: tuple[str, ...] = (),
) -> tuple[str, ...]:
    all_nodes = endpoints | {node}
    listed = dict.fromkeys(host for host in preferred_probe_hosts if host in all_nodes)
    rest = sorted(all_nodes - listed.keys())
    return (*listed.keys(), *rest)


def probe_rank(
    node: str,
    endpoints: frozenset[str],
    preferred_probe_hosts: tuple[str, ...] = (),
) -> int:
    """Return 0-based probe priority rank: listed hosts first, then unlisted lexicographically."""
    return _ordered_probe_hosts(node, endpoints, preferred_probe_hosts).index(node)


def preferred_probe_nodes(
    node: str,
    endpoints: frozenset[str],
    preferred_probe_hosts: tuple[str, ...] = (),
) -> frozenset[str]:
    """Return peer nodes ranked strictly ahead of `node`."""
    ordered = _ordered_probe_hosts(node, endpoints, preferred_probe_hosts)
    return frozenset(ordered[: ordered.index(node)])


def deterministic_probe_jitter_s(node: str, *, max_s: float = PROBE_JITTER_MAX_S) -> float:
    """Deterministic cold-start jitter in `[0, max_s)` derived from the node name."""
    if max_s <= 0.0:
        return 0.0
    digest = hashlib.sha256(f"meiva.balance-probe-jitter/v1:{node}".encode()).digest()
    fraction = int.from_bytes(digest[:8], "big") / float(1 << 64)
    return fraction * max_s


def initial_probe_delay_s(
    rank: int,
    *,
    jitter_s: float = 0.0,
    step_s: float = PROBE_RANK_STEP_S,
) -> float:
    """Cold-start delay before the first balance probe: `rank * step_s + jitter_s`."""
    return max(0.0, rank * step_s + jitter_s)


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
    preferred_probe_hosts: tuple[str, ...] = ()
    cold_start_jitter_s: float = 0.0
    release: str | None = None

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
        return await ask_all(
            self.exchange,
            nodes,
            HOST_STATUS_PEER_PATH,
            b"{}",
            HostStatusAck.model_validate_json,
            limit=HOST_STATUS_PACKET_LIMIT,
        )

    async def balances(self, nodes: frozenset[str]) -> PeerRead[PeerBalances]:
        return await ask_all(
            self.exchange,
            nodes,
            HOST_BALANCES_PEER_PATH,
            b"{}",
            PeerBalances.model_validate_json,
            limit=_BALANCES_REPLY_MAX,
        )

    def probe_rank(self) -> int:
        return probe_rank(self.node, self.endpoints, self.preferred_probe_hosts)

    def initial_probe_delay_s(self) -> float:
        return initial_probe_delay_s(self.probe_rank(), jitter_s=self.cold_start_jitter_s)

    async def should_skip_probe(self, provider: SubscriptionProvider, account: str) -> bool:
        if provider == "claude":
            return False
        preferred = preferred_probe_nodes(self.node, self.endpoints, self.preferred_probe_hosts)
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
            HostStatusAck(ok=True, node=self.node, harnesses=self.harnesses, release=self.release)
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
