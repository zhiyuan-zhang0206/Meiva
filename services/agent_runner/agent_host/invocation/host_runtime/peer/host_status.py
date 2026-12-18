from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Error as SQLiteError

from base.agents.inbox.host_write import NotCurrentHostError
from base.api_contracts.agent_contract import Harness
from base.api_contracts.status import (
    LiveHostPeerObservation,
    LiveHostState,
    LiveHostStatus,
    LiveSubscriptionBalances,
    SubscriptionBalance,
)
from base.cluster.authority.peer_contract.trust import ClusterTrust, PeerContractError
from base.daemon.health import RouteHandler
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from ..config import NodeConfig
from .listener import PeerRoute
from .subscription_balances import LocalSubscriptionBalances

_log = logging.getLogger(__name__)

HOST_STATUS_PATH = "/host-local/status"
HOST_STATUS_PEER_PATH = "/host-local/status-peer"
HOST_BALANCES_PATH = "/host-local/balances"
HOST_BALANCES_PEER_PATH = "/host-local/balances-peer"
HOST_STATUS_PACKET_LIMIT = 2_048
_BALANCES_REPLY_MAX = 32_768
_QUERY_TIMEOUT_S = 1.5
_PEER_REFRESH_INTERVAL = timedelta(seconds=60)
_PEER_FAILURE_RETRY_INTERVAL = timedelta(seconds=2)

type _Answer = tuple[int, bytes, str]


@dataclass(frozen=True, slots=True)
class HostStatusPeer:
    node: str
    endpoints: frozenset[str]
    exchange: AgentMessagePeerExchange
    clock: Callable[[], datetime]
    local_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple

    def routes(self) -> tuple[PeerRoute, ...]:
        return (
            PeerRoute(HOST_STATUS_PEER_PATH, self.receive, HOST_STATUS_PACKET_LIMIT),
            PeerRoute(HOST_BALANCES_PEER_PATH, self.receive_balances, HOST_STATUS_PACKET_LIMIT),
        )

    async def observe(self, node: str) -> LiveHostPeerObservation:
        state: LiveHostState = "unverified"
        if node in self.endpoints:
            try:
                async with asyncio.timeout(_QUERY_TIMEOUT_S):
                    _ = await self.exchange.post_peer(node, HOST_STATUS_PEER_PATH, b"{}", limit=256)
                state = "responding"
            except (OSError, ValueError):
                state = "unavailable"
        return LiveHostPeerObservation(node=node, state=state)

    async def balances(self, node: str) -> tuple[SubscriptionBalance, ...] | None:
        if node not in self.endpoints:
            return None
        try:
            async with asyncio.timeout(_QUERY_TIMEOUT_S):
                reply = await self.exchange.post_peer(
                    node, HOST_BALANCES_PEER_PATH, b"{}", limit=_BALANCES_REPLY_MAX
                )
            result = LiveSubscriptionBalances.model_validate_json(reply)
            if result.unavailable_nodes or any(entry.node != node for entry in result.entries):
                raise PeerContractError("Subscription reply names an unexpected Host")
            return result.entries
        except (OSError, ValueError):
            return None

    async def receive(self, raw: bytes) -> _Answer:
        if raw != b"{}":
            return 400, b'{"error":"host status takes no parameters"}', "application/json"
        return 200, b'{"ok":true}', "application/json"

    async def receive_balances(self, raw: bytes) -> _Answer:
        if raw != b"{}":
            return 400, b'{"error":"subscription balances take no parameters"}', "application/json"
        try:
            entries = await asyncio.to_thread(self.local_balances)
        except OSError:
            return 503, b'{"error":"subscription balances are unavailable"}', "application/json"
        result = LiveSubscriptionBalances(observed_at=self.clock(), entries=entries)
        return 200, result.model_dump_json().encode(), "application/json"


class _PeerBalanceCache:
    def __init__(self) -> None:
        self.entries: dict[str, tuple[SubscriptionBalance, ...]] = {}
        self.failed: set[str] = set()
        self.last_refresh_started: datetime | None = None
        self.wake = asyncio.Event()


@dataclass(frozen=True, slots=True)
class HostStatusService:
    node: str
    read_trust: Callable[[], ClusterTrust]
    clock: Callable[[], datetime]
    peer: HostStatusPeer | None
    local_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple
    local_refresh: Callable[[asyncio.Event], Coroutine[object, object, None]] | None = None
    cluster_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple
    _peer_cache: _PeerBalanceCache = field(
        default_factory=_PeerBalanceCache, init=False, repr=False, compare=False
    )

    def routes(self) -> dict[tuple[str, str], RouteHandler]:
        return {
            ("POST", HOST_STATUS_PATH): self.read,
            ("POST", HOST_BALANCES_PATH): self.read_balances,
        }

    async def read(self, raw: bytes) -> _Answer:
        if raw != b"{}":
            return 400, b'{"error":"host status takes no parameters"}', "application/json"
        try:
            trust = await asyncio.to_thread(self.read_trust)
            peers = await self._collect(trust)
            if (await asyncio.to_thread(self.read_trust)).revision != trust.revision:
                raise PeerContractError("host membership changed during observation")
        except (ValueError, NotCurrentHostError, SQLiteError):
            return 503, b'{"error":"host status is unavailable"}', "application/json"
        result = LiveHostStatus(node=self.node, observed_at=self.clock(), peers=peers)
        return 200, result.model_dump_json().encode(), "application/json"

    async def _collect(self, trust: ClusterTrust) -> tuple[LiveHostPeerObservation, ...]:
        names = self._peer_names(trust)
        peer = self.peer
        if peer is None:
            return tuple(LiveHostPeerObservation(node=node, state="unverified") for node in names)
        return tuple(await asyncio.gather(*(peer.observe(node) for node in names)))

    def _peer_names(self, trust: ClusterTrust) -> list[str]:
        return sorted(
            key.node_id
            for key in trust.revision.keys
            if key.node_id != self.node and key.node_id not in trust.revoked
        )

    async def sync_loop(self, stop: asyncio.Event) -> None:
        if self.local_refresh is None and self.peer is None:
            return
        async with asyncio.TaskGroup() as group:
            if self.local_refresh is not None:
                _ = group.create_task(self.local_refresh(stop))
            if self.peer is not None:
                _ = group.create_task(self._peer_sync_loop(stop))

    async def _peer_sync_loop(self, stop: asyncio.Event) -> None:
        interval_s = _PEER_REFRESH_INTERVAL.total_seconds()
        while not stop.is_set():
            self._peer_cache.wake.clear()
            with suppress(OSError, ValueError, NotCurrentHostError, SQLiteError):
                trust = await asyncio.to_thread(self.read_trust)
                names = self._peer_names(trust)
                if names:
                    self._peer_cache.last_refresh_started = self.clock()
                    await self._refresh_peers(names)
            if not await self._wait_peer_interval(stop, interval_s):
                return

    async def _wait_peer_interval(self, stop: asyncio.Event, interval_s: float) -> bool:
        deadline = asyncio.get_running_loop().time() + interval_s
        while not stop.is_set():
            if self._peer_cache.wake.is_set():
                return True
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return True
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=min(remaining, 0.5))
        return False

    async def read_balances(self, raw: bytes) -> _Answer:
        if raw != b"{}":
            return 400, b'{"error":"subscription balances take no parameters"}', "application/json"
        try:
            trust = await asyncio.to_thread(self.read_trust)
            names = self._peer_names(trust)
            local = await asyncio.to_thread(self.local_balances)
            replicated = await asyncio.to_thread(self.cluster_balances)
            now = self.clock()
            remote, failed = self._cached_peers(names)
            self._signal_peer_refresh(names, now)
            result = self._merge_balances(
                names, local, remote, failed=failed, replicated=replicated
            )
        except (ValueError, OSError, NotCurrentHostError, SQLiteError):
            return 503, b'{"error":"subscription balances are unavailable"}', "application/json"
        return 200, result.model_dump_json().encode(), "application/json"

    def _cached_peers(
        self, names: list[str]
    ) -> tuple[list[tuple[SubscriptionBalance, ...] | None], frozenset[str]]:
        if self.peer is None:
            return [None for _ in names], frozenset(names)
        active = set(names)
        for stale_node in tuple(self._peer_cache.entries):
            if stale_node not in active:
                _ = self._peer_cache.entries.pop(stale_node, None)
        self._peer_cache.failed.intersection_update(active)
        remote = [self._peer_cache.entries.get(node) for node in names]
        return remote, frozenset(self._peer_cache.failed)

    def _signal_peer_refresh(self, names: list[str], now: datetime) -> None:
        if self.peer is None or not names:
            return
        started = self._peer_cache.last_refresh_started
        interval = (
            _PEER_FAILURE_RETRY_INTERVAL if self._peer_cache.failed else _PEER_REFRESH_INTERVAL
        )
        if started is not None and started <= now and now - started < interval:
            return
        self._peer_cache.wake.set()

    async def _refresh_one_peer(self, node: str) -> None:
        peer = self.peer
        if peer is None:
            return
        entries = await peer.balances(node)
        if entries is None:
            self._peer_cache.failed.add(node)
        else:
            self._peer_cache.entries[node] = entries
            self._peer_cache.failed.discard(node)

    async def _refresh_peers(self, names: list[str]) -> None:
        if self.peer is None or not names:
            return
        async with asyncio.TaskGroup() as group:
            for node in names:
                _ = group.create_task(self._refresh_one_peer(node))

    def _merge_balances(
        self,
        names: list[str],
        local: tuple[SubscriptionBalance, ...],
        remote: Sequence[tuple[SubscriptionBalance, ...] | None],
        *,
        failed: frozenset[str] | None = None,
        replicated: tuple[SubscriptionBalance, ...] = (),
    ) -> LiveSubscriptionBalances:
        now = self.clock()
        values: dict[tuple[str, str], SubscriptionBalance] = {}
        synthetic_by_provider: dict[str, list[SubscriptionBalance]] = {}
        unavailable = _collect_peer_sources(
            [self.node, *names], [local, *remote], values, synthetic_by_provider, failed, now
        )
        _collect_node_balances(
            values,
            synthetic_by_provider,
            tuple(e for e in replicated if e.observed_at is None or e.observed_at <= now),
            now,
        )
        _apply_synthetic_balances(values, synthetic_by_provider, now)
        all_satisfied = bool(values) and all(
            _is_fresh_balance(entry, now) for entry in values.values()
        )
        return LiveSubscriptionBalances(
            observed_at=now,
            entries=tuple(value for _, value in sorted(values.items())),
            unavailable_nodes=() if all_satisfied else tuple(sorted(unavailable)),
        )


def _collect_peer_sources(
    nodes: Sequence[str],
    sources: Sequence[tuple[SubscriptionBalance, ...] | None],
    values: dict[tuple[str, str], SubscriptionBalance],
    synthetic_by_provider: dict[str, list[SubscriptionBalance]],
    failed: frozenset[str] | None,
    now: datetime,
) -> set[str]:
    unavailable: set[str] = set() if failed is None else set(failed)
    for node, entries in zip(nodes, sources, strict=True):
        if entries is None:
            if failed is None:
                unavailable.add(node)
            continue
        if any(entry.observed_at is not None and entry.observed_at > now for entry in entries):
            unavailable.add(node)
            continue
        _collect_node_balances(values, synthetic_by_provider, entries, now)
    return unavailable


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


def _merge_local_sources(
    node: str,
    primary: Callable[[], tuple[SubscriptionBalance, ...]],
    secondary: Callable[[], tuple[SubscriptionBalance, ...]] | None,
    clock: Callable[[], datetime],
) -> tuple[SubscriptionBalance, ...]:
    if secondary is None:
        return primary()
    now = clock()
    by_key: dict[tuple[str, str], SubscriptionBalance] = {}
    for entry in (*primary(), *secondary()):
        if entry.node != node or (entry.observed_at is not None and entry.observed_at > now):
            continue
        key = entry.provider, entry.account
        existing = by_key.get(key)
        if existing is None or _is_better_balance(entry, existing, now):
            by_key[key] = entry
    return tuple(value for _, value in sorted(by_key.items()))


def _balance_probe(
    harness: Harness, executable: Path | None, user_home: Path
) -> tuple[Path, Path] | None:
    if executable is None:
        return None
    try:
        return executable, NodeConfig.default_external_provider_home(harness.value, user_home)
    except (OSError, RuntimeError) as exc:
        _log.error("Cannot probe %s subscription balance: %s", harness.value, exc)
        return None


def host_status(
    config: NodeConfig,
    home: Path,
    uid: int,
    read_trust: Callable[[], ClusterTrust],
    clock: Callable[[], datetime],
    peer: HostStatusPeer | None,
    *,
    user_home: Path,
    environ: Mapping[str, str] | None = None,
    on_persist_balance: Callable[[SubscriptionBalance], None] | None = None,
    local_host_balances: Callable[[], tuple[SubscriptionBalance, ...]] | None = None,
    cluster_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple,
) -> HostStatusService:
    balances = LocalSubscriptionBalances(
        home,
        config.node,
        uid,
        config.subscription_balances,
        clock,
        antigravity=_balance_probe(Harness.ANTIGRAVITY, config.antigravity, user_home),
        codex=_balance_probe(Harness.CODEX, config.codex, user_home),
        claude=config.claude,
        environ={} if environ is None else environ,
        on_persist=on_persist_balance,
    )
    local_reader = (
        balances.read
        if local_host_balances is None
        else lambda: _merge_local_sources(config.node, balances.read, local_host_balances, clock)
    )
    bound = None if peer is None else replace(peer, local_balances=local_reader)
    return HostStatusService(
        config.node,
        read_trust,
        clock,
        bound,
        local_reader,
        balances.refresh_loop,
        cluster_balances,
    )
