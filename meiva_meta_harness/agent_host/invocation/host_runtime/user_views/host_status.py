from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Error as SQLiteError
from typing import Protocol, Self

from pydantic import model_validator

from base.api_contracts.host.status import (
    LiveHostPeerObservation,
    LiveHostStatus,
    LiveSubscriptionBalances,
    SubscriptionBalance,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.status_contracts import (
    HostStatusAck,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import SNAPSHOT_TIMEOUT_S, PeerRead

type _Answer = tuple[int, bytes, str]
_JSON = "application/json"


class PeerBalances(LiveSubscriptionBalances):
    node: str

    @model_validator(mode="after")
    def local_only(self) -> Self:
        if self.unavailable_hosts or any(entry.node != self.node for entry in self.entries):
            raise ValueError("Subscription reply contains nonlocal data")
        return self


class StatusPeers(Protocol):
    async def observations(self, nodes: frozenset[str]) -> PeerRead[HostStatusAck]: ...

    async def balances(self, nodes: frozenset[str]) -> PeerRead[PeerBalances]: ...


def _error(status: int, message: str) -> _Answer:
    return status, PeerErrorReply(error=message).model_dump_json().encode("utf-8"), _JSON


@dataclass(frozen=True, slots=True)
class HostStatusService:
    node: str
    known_hosts: frozenset[str]
    clock: Callable[[], datetime]
    peer: StatusPeers | None
    local_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple
    local_refresh: Callable[[asyncio.Event], Coroutine[object, object, None]] | None = None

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
            else LiveHostPeerObservation(node=node, state="responding", harnesses=reply.harnesses)
            for node in sorted(nodes)
        )
        result = LiveHostStatus(
            node=self.node,
            observed_at=self.clock(),
            peers=peers,
            unavailable_hosts=snapshot.unavailable_hosts,
        )
        return 200, result.model_dump_json().encode(), _JSON

    async def sync_loop(self, stop: asyncio.Event) -> None:
        if self.local_refresh is not None:
            await self.local_refresh(stop)

    async def read_balances(self) -> _Answer:
        nodes = self.known_hosts - {self.node}
        try:
            local, remote = await asyncio.gather(
                self._read_local(),
                self._read_peers(nodes),
            )
            result = self._merge_balances(local, remote)
        except (ValueError, OSError, NotCurrentHostError, SQLiteError, TimeoutError):
            return _error(503, "subscription balances are unavailable")
        return 200, result.model_dump_json().encode(), _JSON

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
        synthetic: dict[str, list[SubscriptionBalance]] = {}
        unavailable = set(remote.unavailable_hosts)
        _collect_node_balances(values, synthetic, local, now)
        for node, reply in remote.replies.items():
            if any(
                entry.observed_at is not None and entry.observed_at > now for entry in reply.entries
            ):
                unavailable.add(node)
            else:
                _collect_node_balances(values, synthetic, reply.entries, now)
        _apply_synthetic_balances(values, synthetic, now)
        return LiveSubscriptionBalances(
            observed_at=now,
            entries=tuple(value for _, value in sorted(values.items())),
            unavailable_hosts=tuple(sorted(unavailable)),
        )


def _is_fresh_balance(entry: SubscriptionBalance, now: datetime) -> bool:
    return (
        bool(entry.windows)
        and entry.observed_at is not None
        and entry.expires_at is not None
        and entry.expires_at > now
    )


def _is_better_balance(
    candidate: SubscriptionBalance, existing: SubscriptionBalance, now: datetime
) -> bool:
    if candidate.observed_at is None:
        return False
    if existing.observed_at is None:
        return True
    if candidate.observed_at != existing.observed_at:
        return candidate.observed_at > existing.observed_at
    cand_fresh = _is_fresh_balance(candidate, now)
    exist_fresh = _is_fresh_balance(existing, now)
    if cand_fresh != exist_fresh:
        return cand_fresh
    return len(candidate.windows) > len(existing.windows)


def _collect_node_balances(
    values: dict[tuple[str, str], SubscriptionBalance],
    synthetic_by_provider: dict[str, list[SubscriptionBalance]],
    entries: tuple[SubscriptionBalance, ...],
    now: datetime,
) -> None:
    for entry in entries:
        if (
            entry.account == entry.provider
            and bool(entry.windows)
            and entry.observed_at is not None
        ):
            synthetic_by_provider.setdefault(entry.provider, []).append(entry)
            continue
        key = entry.provider, entry.account
        existing = values.get(key)
        if existing is None or _is_better_balance(entry, existing, now):
            values[key] = entry


def _apply_synthetic_balances(
    values: dict[tuple[str, str], SubscriptionBalance],
    synthetic_by_provider: Mapping[str, Sequence[SubscriptionBalance]],
    now: datetime,
) -> None:
    for provider, synthetic in synthetic_by_provider.items():
        if not synthetic:
            continue
        best = max(synthetic, key=lambda entry: entry.observed_at or now)
        explicit = [key for key in values if key[0] == provider]
        if not explicit:
            values[(provider, provider)] = best
            continue
        if len(explicit) == 1 and _is_better_balance(best, values[explicit[0]], now):
            values[explicit[0]] = best.model_copy(update={"account": explicit[0][1]})
