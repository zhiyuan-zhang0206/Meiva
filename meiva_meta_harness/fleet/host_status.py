from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Error as SQLiteError

from pydantic import BaseModel, ConfigDict

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.status import (
    BalanceRateLimitedError,
    SubscriptionBalance,
    SubscriptionProvider,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    BalanceOffer,
    LocalBalanceRefresher,
    PeerBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.status_contracts import (
    HostStatusAck,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import PULL_TIMEOUT_S, ask_all, ask_any, ask_owner
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.host.net.peer_exchange import (
    PeerErrorReply,
    PeerHTTPStatusError,
    PeerUnconfirmedError,
)
from meiva_meta_harness.host.net.read_snapshot import PeerRead

HOST_STATUS_PEER_PATH = "/host-local/status-peer"
HOST_BALANCES_PEER_PATH = "/host-local/balances-peer"
HOST_STATUS_PACKET_LIMIT = 2_048
_BALANCES_REPLY_MAX = 32_768
_REFRESH_PATH = "/host-local/balances-refresh-peer"
# A probe runs a CLI that may take 15 s to answer.
_REFRESH_TIMEOUT_S = 30.0
type _Answer = tuple[int, bytes, str]
_JSON = "application/json"


class HostStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    """Status and balance reads use the listener's cluster bearer gate."""


class _RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    provider: SubscriptionProvider
    force: bool = False


def _error(status: int, message: str) -> _Answer:
    return status, PeerErrorReply(error=message).model_dump_json().encode("utf-8"), _JSON


@dataclass(frozen=True, slots=True)
class HostStatusPeer:
    node: str
    endpoints: frozenset[str]
    exchange: AgentMessagePeerExchange
    clock: Callable[[], datetime]
    local_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple
    local_offers: Callable[[], tuple[BalanceOffer, ...]] = tuple
    local_refresh: LocalBalanceRefresher | None = None
    harnesses: tuple[Harness, ...] = ()

    def routes(self) -> tuple[PeerRoute, ...]:
        return (
            PeerRoute(HOST_STATUS_PEER_PATH, self.receive, HOST_STATUS_PACKET_LIMIT),
            PeerRoute(HOST_BALANCES_PEER_PATH, self.receive_balances, HOST_STATUS_PACKET_LIMIT),
            PeerRoute(_REFRESH_PATH, self.receive_refresh, HOST_STATUS_PACKET_LIMIT),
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

    async def probe_any(
        self,
        hosts: frozenset[str],
        provider: SubscriptionProvider,
        probe_here: Callable[[SubscriptionProvider], Awaitable[None]],
        rng: random.Random,
        *,
        force: bool = False,
    ) -> None:
        """Have one of the Hosts logged into an account read its balance.

        Tries another Host when one cannot be reached or cannot serve the request, but stops
        immediately when a Host reports upstream rate limiting or provider cooldown (HTTP 429).
        """
        request = (
            _RefreshRequest(provider=provider, force=force)
            .model_dump_json(exclude_defaults=True)
            .encode()
        )

        async def ask(host: str) -> None:
            if host == self.node:
                await probe_here(provider)
                return
            try:
                _ = await ask_owner(
                    self.exchange,
                    host,
                    _REFRESH_PATH,
                    request,
                    limit=HOST_STATUS_PACKET_LIMIT,
                    timeout=_REFRESH_TIMEOUT_S,
                )
            except PeerUnconfirmedError as error:
                if (
                    isinstance(error.__cause__, PeerHTTPStatusError)
                    and error.__cause__.status == 429
                ):
                    raise BalanceRateLimitedError(
                        f"the {provider} balance probe is rate limited or cooling down"
                    ) from error.__cause__
                raise

        await ask_any(hosts, ask, rng=rng)

    async def receive_refresh(self, raw: bytes) -> _Answer:
        try:
            request = _RefreshRequest.model_validate_json(raw)
        except ValueError:
            return _error(400, "invalid balance refresh request")
        if self.local_refresh is None:
            return _error(503, "the balance could not be read")
        try:
            ok = await self.local_refresh(request.provider, force=request.force)
        except BalanceRateLimitedError:
            return _error(429, "subscription balance probe is rate limited or cooling down")
        if not ok:
            return _error(503, "the balance could not be read")
        return 200, b"{}", _JSON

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
                offers = await asyncio.to_thread(self.local_offers)
        except (OSError, SQLiteError, TimeoutError):
            return _error(503, "subscription balances are unavailable")
        result = PeerBalances(
            node=self.node,
            observed_at=self.clock(),
            entries=entries,
            offers=offers,
            unavailable_hosts=(),
        )
        return 200, result.model_dump_json().encode(), _JSON
