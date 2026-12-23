from __future__ import annotations

import asyncio
import logging
import random
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from sqlite3 import Error as SQLiteError
from typing import Protocol, Self

from pydantic import BaseModel, ConfigDict, model_validator

from base.api_contracts.host.status import (
    LiveHostPeerObservation,
    LiveHostStatus,
    LiveSubscriptionBalances,
    SubscriptionBalance,
    SubscriptionProvider,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.status_contracts import (
    HostStatusAck,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import SNAPSHOT_TIMEOUT_S, PeerRead

_log = logging.getLogger(__name__)
type _Answer = tuple[int, bytes, str]
_JSON = "application/json"


class BalanceOffer(BaseModel):
    """An account one Host can read the balance of."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    provider: SubscriptionProvider
    account: str


class PeerBalances(LiveSubscriptionBalances):
    node: str
    offers: tuple[BalanceOffer, ...] = ()

    @model_validator(mode="after")
    def local_only(self) -> Self:
        if self.unavailable_hosts or any(entry.node != self.node for entry in self.entries):
            raise ValueError("Subscription reply contains nonlocal data")
        return self


class StatusPeers(Protocol):
    async def observations(self, nodes: frozenset[str]) -> PeerRead[HostStatusAck]: ...

    async def balances(self, nodes: frozenset[str]) -> PeerRead[PeerBalances]: ...

    async def probe_any(
        self,
        hosts: frozenset[str],
        provider: SubscriptionProvider,
        probe_here: Callable[[SubscriptionProvider], Awaitable[None]],
        rng: random.Random,
    ) -> None: ...


def _error(status: int, message: str) -> _Answer:
    return status, PeerErrorReply(error=message).model_dump_json().encode("utf-8"), _JSON


@dataclass(frozen=True, slots=True)
class HostStatusService:
    node: str
    known_hosts: frozenset[str]
    clock: Callable[[], datetime]
    peer: StatusPeers | None
    local_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple
    local_offers: Callable[[], tuple[BalanceOffer, ...]] = tuple
    local_refresh: Callable[[SubscriptionProvider], Awaitable[bool]] | None = None
    release: str | None = None
    rng: random.Random = field(default_factory=random.Random)
    # One probe per account at a time, started by a page read and finished after it.
    _probes: dict[tuple[SubscriptionProvider, str], asyncio.Task[None]] = field(
        default_factory=dict[tuple[SubscriptionProvider, str], asyncio.Task[None]], init=False
    )

    async def read(self) -> _Answer:
        nodes = self.known_hosts - {self.node}
        snapshot: PeerRead[HostStatusAck] = (
            PeerRead({}, tuple(sorted(nodes)))
            if self.peer is None
            else await self.peer.observations(nodes)
        )
        peers = tuple(
            LiveHostPeerObservation(node=node, state="unavailable")
            if (reply := snapshot.replies.get(node)) is None
            else LiveHostPeerObservation(node=node, state="responding", release=reply.release)
            for node in sorted(nodes)
        )
        result = LiveHostStatus(
            node=self.node,
            observed_at=self.clock(),
            peers=peers,
            unavailable_hosts=snapshot.unavailable_hosts,
            release=self.release,
        )
        return 200, result.model_dump_json().encode(), _JSON

    async def run(self, stop: asyncio.Event) -> None:
        """Stop the probes still running when the Host stops."""
        _ = await stop.wait()
        probes = tuple(self._probes.values())
        for probe in probes:
            _ = probe.cancel()
        _ = await asyncio.gather(*probes, return_exceptions=True)

    async def read_balances(self) -> _Answer:
        nodes = self.known_hosts - {self.node}
        try:
            local, offers, remote = await asyncio.gather(
                self._read_local(),
                asyncio.to_thread(self.local_offers),
                self._read_peers(nodes),
            )
            result = self._merge_balances(local, remote)
        except (ValueError, OSError, NotCurrentHostError, SQLiteError, TimeoutError):
            return _error(503, "subscription balances are unavailable")
        # The page gets what is stored now; a later read gets what these probes find.
        self._probe_stale(result, {self.node: offers} | _peer_offers(remote))
        return 200, result.model_dump_json().encode(), _JSON

    def _probe_stale(
        self, read: LiveSubscriptionBalances, offers: Mapping[str, tuple[BalanceOffer, ...]]
    ) -> None:
        recent = {
            (entry.provider, entry.account)
            for entry in read.entries
            if entry.is_recent_at(read.observed_at)
        }
        holders: defaultdict[tuple[SubscriptionProvider, str], set[str]] = defaultdict(set)
        for host, offered in offers.items():
            for offer in offered:
                holders[offer.provider, offer.account].add(host)
        for key, hosts in holders.items():
            if key in recent or key in self._probes:
                continue
            probe = asyncio.create_task(self._probe(key[0], frozenset(hosts)))
            self._probes[key] = probe
            probe.add_done_callback(partial(self._probe_done, key))

    def _probe_done(self, key: tuple[SubscriptionProvider, str], _: asyncio.Task[None]) -> None:
        del self._probes[key]

    async def _probe(self, provider: SubscriptionProvider, hosts: frozenset[str]) -> None:
        try:
            if self.peer is None:
                await self._probe_here(provider)
            else:
                await self.peer.probe_any(hosts, provider, self._probe_here, self.rng)
        except (OSError, SQLiteError, ValueError) as error:
            _log.warning("No %s balance reading: %s", provider, error)

    async def _probe_here(self, provider: SubscriptionProvider) -> None:
        if self.local_refresh is None or not await self.local_refresh(provider):
            raise ConnectionError(f"the {provider} balance could not be read on this Host")

    async def _read_local(self) -> tuple[SubscriptionBalance, ...]:
        async with asyncio.timeout(SNAPSHOT_TIMEOUT_S):
            return await asyncio.to_thread(self.local_balances)

    async def _read_peers(self, nodes: frozenset[str]) -> PeerRead[PeerBalances]:
        if self.peer is None:
            return PeerRead({}, tuple(sorted(nodes)))
        return await self.peer.balances(nodes)

    def _merge_balances(
        self,
        local: tuple[SubscriptionBalance, ...],
        remote: PeerRead[PeerBalances],
    ) -> LiveSubscriptionBalances:
        now = self.clock()
        values: dict[tuple[str, str], SubscriptionBalance] = {}
        unavailable = set(remote.unavailable_hosts)
        _collect_node_balances(values, local, now)
        for node, reply in remote.replies.items():
            if any(
                entry.observed_at is not None and entry.observed_at > now for entry in reply.entries
            ):
                unavailable.add(node)
            else:
                _collect_node_balances(values, reply.entries, now)
        return LiveSubscriptionBalances(
            observed_at=now,
            entries=tuple(value for _, value in sorted(values.items())),
            unavailable_hosts=tuple(sorted(unavailable)),
        )


def _peer_offers(remote: PeerRead[PeerBalances]) -> dict[str, tuple[BalanceOffer, ...]]:
    return {host: reply.offers for host, reply in remote.replies.items()}


def _is_better_balance(
    candidate: SubscriptionBalance, existing: SubscriptionBalance, now: datetime
) -> bool:
    if candidate.observed_at is None:
        return False
    if existing.observed_at is None:
        return True
    cand_fresh = candidate.is_fresh_at(now)
    exist_fresh = existing.is_fresh_at(now)
    if cand_fresh != exist_fresh:
        return cand_fresh
    if candidate.observed_at != existing.observed_at:
        return candidate.observed_at > existing.observed_at
    return len(candidate.windows) > len(existing.windows)


def _collect_node_balances(
    values: dict[tuple[str, str], SubscriptionBalance],
    entries: tuple[SubscriptionBalance, ...],
    now: datetime,
) -> None:
    for entry in entries:
        key = entry.provider, entry.account
        existing = values.get(key)
        if existing is None or _is_better_balance(entry, existing, now):
            values[key] = entry
