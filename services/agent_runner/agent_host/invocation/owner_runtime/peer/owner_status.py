from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.api_contracts.status import (
    LiveOwnerPeerObservation,
    LiveOwnerState,
    LiveOwnerStatus,
    LiveSubscriptionBalances,
    SubscriptionBalance,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    body_digest,
    canonical_json,
    check_signature,
)
from base.daemon.health import RouteHandler
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from ..config import NodeConfig
from .listener import PeerRoute
from .subscription_balances import LocalSubscriptionBalances

OWNER_STATUS_PATH = "/owner-local/status"
OWNER_STATUS_PEER_PATH = "/owner-local/status-peer"
OWNER_BALANCES_PATH = "/owner-local/balances"
OWNER_BALANCES_PEER_PATH = "/owner-local/balances-peer"
OWNER_STATUS_PACKET_LIMIT = 2_048
_BALANCES_REPLY_MAX = 32_768
_BALANCES_DOMAIN = "meiva.subscription-balances.challenge.v1"
_QUERY_TIMEOUT_S = 1.5
_FRESHNESS = timedelta(seconds=10)
_PEER_REFRESH_INTERVAL = timedelta(seconds=60)
_PEER_FAILURE_RETRY_INTERVAL = timedelta(seconds=2)

type _Answer = tuple[int, bytes, str]
type _Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class OwnerStatusChallenge(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    domain: Literal[
        "meiva.owner-status.challenge.v1", "meiva.subscription-balances.challenge.v1"
    ] = "meiva.owner-status.challenge.v1"
    cluster: str
    membership: _Digest
    sender: str
    audience: str
    nonce: _Digest
    issued_at: AwareDatetime

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class SignedOwnerStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    payload: str
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


def reply_message(payload: bytes) -> bytes:
    return canonical_json(
        {"domain": "meiva.owner-status.reply.v1", "request": body_digest(payload)}
    )


def balances_reply_message(challenge: bytes, payload: bytes) -> bytes:
    return canonical_json(
        {
            "domain": "meiva.subscription-balances.reply.v1",
            "request": body_digest(challenge),
            "response": body_digest(payload),
        }
    )


@dataclass(frozen=True, slots=True)
class LiveOwnerStatusPeer:
    node: str
    endpoints: frozenset[str]
    read_trust: Callable[[], ClusterTrust]
    exchange: AgentMessagePeerExchange
    sign: Callable[[bytes], bytes]
    nonce: Callable[[], str]
    clock: Callable[[], datetime]
    local_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple

    def routes(self) -> tuple[PeerRoute, PeerRoute]:
        return (
            PeerRoute(OWNER_STATUS_PEER_PATH, self.receive, OWNER_STATUS_PACKET_LIMIT),
            PeerRoute(OWNER_BALANCES_PEER_PATH, self.receive_balances, OWNER_STATUS_PACKET_LIMIT),
        )

    async def observe(self, node: str, trust: ClusterTrust) -> LiveOwnerPeerObservation:
        state: LiveOwnerState = "unverified"
        if node in self.endpoints:
            try:
                async with asyncio.timeout(_QUERY_TIMEOUT_S):
                    await self._probe(node, trust)
                state = "responding"
            except (OSError, ValueError, SQLiteError, NotCurrentOwnerError):
                state = "unavailable"
        return LiveOwnerPeerObservation(node=node, state=state)

    async def _probe(self, node: str, trust: ClusterTrust) -> None:
        raw, signed = self._challenge(node, trust, balances=False)
        reply = await self.exchange.post_peer(node, OWNER_STATUS_PEER_PATH, signed, limit=64)
        check_signature(trust.verify, trust.require_active(node), reply_message(raw), reply)

    def _challenge(self, node: str, trust: ClusterTrust, *, balances: bool) -> tuple[bytes, bytes]:
        challenge = OwnerStatusChallenge(
            domain=_BALANCES_DOMAIN if balances else "meiva.owner-status.challenge.v1",
            cluster=trust.cluster_id,
            membership=trust.revision.digest,
            sender=self.node,
            audience=node,
            nonce=self.nonce(),
            issued_at=self.clock(),
        )
        raw = challenge.wire()
        signed = SignedOwnerStatus(payload=raw.decode(), signature=self.sign(raw).hex())
        return raw, signed.model_dump_json().encode()

    async def balances(
        self, node: str, trust: ClusterTrust
    ) -> tuple[SubscriptionBalance, ...] | None:
        if node not in self.endpoints:
            return None
        try:
            async with asyncio.timeout(_QUERY_TIMEOUT_S):
                raw, request = self._challenge(node, trust, balances=True)
                reply = await self.exchange.post_peer(
                    node, OWNER_BALANCES_PEER_PATH, request, limit=_BALANCES_REPLY_MAX
                )
            signed = SignedOwnerStatus.model_validate_json(reply)
            payload = signed.payload.encode()
            check_signature(
                trust.verify,
                trust.require_active(node),
                balances_reply_message(raw, payload),
                bytes.fromhex(signed.signature),
            )
            result = LiveSubscriptionBalances.model_validate_json(payload)
            if result.unavailable_nodes or any(entry.node != node for entry in result.entries):
                raise PeerContractError("Subscription reply names an unexpected Owner")
            return result.entries
        except (OSError, ValueError, SQLiteError, NotCurrentOwnerError):
            return None

    async def receive(self, raw: bytes) -> _Answer:
        try:
            answer = await asyncio.to_thread(self._respond, raw)
        except (ValueError, NotCurrentOwnerError, SQLiteError):
            return 403, b'{"error":"owner status proof refused"}', "application/json"
        return 200, answer, "application/octet-stream"

    def _respond(self, raw: bytes) -> bytes:
        return self.sign(reply_message(self._authorize(raw, balances=False)))

    async def receive_balances(self, raw: bytes) -> _Answer:
        try:
            answer = await asyncio.to_thread(self._respond_balances, raw)
        except (ValueError, OSError, NotCurrentOwnerError, SQLiteError):
            return 403, b'{"error":"subscription balance proof refused"}', "application/json"
        return 200, answer, "application/octet-stream"

    def _respond_balances(self, raw: bytes) -> bytes:
        challenge = self._authorize(raw, balances=True)
        entries = self.local_balances()
        result = LiveSubscriptionBalances(observed_at=self.clock(), entries=entries)
        payload = result.model_dump_json()
        return (
            SignedOwnerStatus(
                payload=payload,
                signature=self.sign(balances_reply_message(challenge, payload.encode())).hex(),
            )
            .model_dump_json()
            .encode()
        )

    def _authorize(self, raw: bytes, *, balances: bool) -> bytes:
        signed = SignedOwnerStatus.model_validate_json(raw)
        payload = signed.payload.encode()
        challenge = OwnerStatusChallenge.model_validate_json(payload)
        trust = self.read_trust()
        if (
            payload != challenge.wire()
            or (challenge.domain == _BALANCES_DOMAIN) != balances
            or (challenge.cluster, challenge.membership, challenge.audience)
            != (trust.cluster_id, trust.revision.digest, self.node)
            or challenge.sender == self.node
            or abs(self.clock() - challenge.issued_at) > _FRESHNESS
        ):
            raise PeerContractError("owner status challenge is outside its current peer scope")
        check_signature(
            trust.verify,
            trust.require_active(challenge.sender),
            payload,
            bytes.fromhex(signed.signature),
        )
        return payload


class _PeerBalanceCache:
    def __init__(self) -> None:
        self.entries: dict[str, tuple[SubscriptionBalance, ...]] = {}
        self.failed: set[str] = set()
        self.last_refresh_started: datetime | None = None
        self.wake = asyncio.Event()


@dataclass(frozen=True, slots=True)
class LocalOwnerStatus:
    node: str
    read_trust: Callable[[], ClusterTrust]
    clock: Callable[[], datetime]
    peer: LiveOwnerStatusPeer | None
    local_balances: Callable[[], tuple[SubscriptionBalance, ...]] = tuple
    local_refresh: Callable[[asyncio.Event], Coroutine[object, object, None]] | None = None
    _peer_cache: _PeerBalanceCache = field(
        default_factory=_PeerBalanceCache, init=False, repr=False, compare=False
    )

    def routes(self) -> dict[tuple[str, str], RouteHandler]:
        return {
            ("POST", OWNER_STATUS_PATH): self.read,
            ("POST", OWNER_BALANCES_PATH): self.read_balances,
        }

    async def read(self, raw: bytes) -> _Answer:
        if raw != b"{}":
            return 400, b'{"error":"owner status takes no parameters"}', "application/json"
        try:
            trust = await asyncio.to_thread(self.read_trust)
            peers = await self._collect(trust)
            if (await asyncio.to_thread(self.read_trust)).revision != trust.revision:
                raise PeerContractError("owner membership changed during observation")
        except (ValueError, NotCurrentOwnerError, SQLiteError):
            return 503, b'{"error":"owner status is unavailable"}', "application/json"
        result = LiveOwnerStatus(node=self.node, observed_at=self.clock(), peers=peers)
        return 200, result.model_dump_json().encode(), "application/json"

    async def _collect(self, trust: ClusterTrust) -> tuple[LiveOwnerPeerObservation, ...]:
        names = self._peer_names(trust)
        peer = self.peer
        if peer is None:
            return tuple(LiveOwnerPeerObservation(node=node, state="unverified") for node in names)
        return tuple(await asyncio.gather(*(peer.observe(node, trust) for node in names)))

    def _peer_names(self, trust: ClusterTrust) -> list[str]:
        return sorted(
            key.node_id
            for key in trust.revision.keys
            if key.node_id != self.node and key.node_id not in trust.revoked
        )

    async def sync_loop(self, stop: asyncio.Event) -> None:
        async with asyncio.TaskGroup() as group:
            if self.local_refresh is not None:
                _ = group.create_task(self.local_refresh(stop))
            if self.peer is not None:
                _ = group.create_task(self._peer_sync_loop(stop))

    async def _peer_sync_loop(self, stop: asyncio.Event) -> None:
        interval_s = _PEER_REFRESH_INTERVAL.total_seconds()
        while not stop.is_set():
            self._peer_cache.wake.clear()
            with suppress(OSError, ValueError, NotCurrentOwnerError, SQLiteError):
                trust = await asyncio.to_thread(self.read_trust)
                names = self._peer_names(trust)
                if names:
                    self._peer_cache.last_refresh_started = self.clock()
                    await self._refresh_peers(names, trust)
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
            now = self.clock()
            remote, failed = self._cached_peers(names)
            self._signal_peer_refresh(names, now)
            result = self._merge_balances(names, local, remote, failed=failed)
        except (ValueError, OSError, NotCurrentOwnerError, SQLiteError):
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

    async def _refresh_one_peer(self, node: str, trust: ClusterTrust) -> None:
        peer = self.peer
        if peer is None:
            return
        entries = await peer.balances(node, trust)
        if entries is None:
            self._peer_cache.failed.add(node)
        else:
            self._peer_cache.entries[node] = entries
            self._peer_cache.failed.discard(node)

    async def _refresh_peers(self, names: list[str], trust: ClusterTrust) -> None:
        if self.peer is None or not names:
            return
        async with asyncio.TaskGroup() as group:
            for node in names:
                _ = group.create_task(self._refresh_one_peer(node, trust))

    def _merge_balances(
        self,
        names: list[str],
        local: tuple[SubscriptionBalance, ...],
        remote: Sequence[tuple[SubscriptionBalance, ...] | None],
        *,
        failed: frozenset[str] | None = None,
    ) -> LiveSubscriptionBalances:
        now = self.clock()
        values: dict[tuple[str, str], SubscriptionBalance] = {}
        synthetic_agy: list[SubscriptionBalance] = []
        unavailable: set[str] = set() if failed is None else set(failed)
        for node, entries in zip([self.node, *names], [local, *remote], strict=True):
            if entries is None:
                if failed is None:
                    unavailable.add(node)
                continue
            if any(entry.observed_at is not None and entry.observed_at > now for entry in entries):
                unavailable.add(node)
                continue
            _collect_node_balances(values, synthetic_agy, entries, now)
        _apply_synthetic_antigravity(values, synthetic_agy, now)
        all_satisfied = bool(values) and all(
            _is_fresh_balance(entry, now) for entry in values.values()
        )
        return LiveSubscriptionBalances(
            observed_at=now,
            entries=tuple(value for _, value in sorted(values.items())),
            unavailable_nodes=() if all_satisfied else tuple(sorted(unavailable)),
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
    cand_fresh = _is_fresh_balance(candidate, now)
    exist_fresh = _is_fresh_balance(existing, now)
    if cand_fresh != exist_fresh:
        return cand_fresh
    if candidate.observed_at is None:
        return False
    if existing.observed_at is None:
        return True
    if candidate.observed_at != existing.observed_at:
        return candidate.observed_at > existing.observed_at
    return len(candidate.windows) > len(existing.windows)


def _collect_node_balances(
    values: dict[tuple[str, str], SubscriptionBalance],
    synthetic_agy: list[SubscriptionBalance],
    entries: tuple[SubscriptionBalance, ...],
    now: datetime,
) -> None:
    for entry in entries:
        if (
            entry.provider == "antigravity"
            and entry.account == "antigravity"
            and entry.expires_at is not None
            and entry.expires_at > now
        ):
            synthetic_agy.append(entry)
            continue
        key = entry.provider, entry.account
        existing = values.get(key)
        if existing is None or _is_better_balance(entry, existing, now):
            values[key] = entry


def _apply_synthetic_antigravity(
    values: dict[tuple[str, str], SubscriptionBalance],
    synthetic: list[SubscriptionBalance],
    now: datetime,
) -> None:
    if not synthetic:
        return
    best = max(synthetic, key=lambda entry: entry.observed_at or now)
    explicit = [key for key in values if key[0] == "antigravity"]
    if not explicit:
        values[("antigravity", "antigravity")] = best
        return
    if len(explicit) == 1 and _is_better_balance(best, values[explicit[0]], now):
        values[explicit[0]] = best.model_copy(update={"account": explicit[0][1]})


def owner_status(
    config: NodeConfig,
    home: Path,
    uid: int,
    read_trust: Callable[[], ClusterTrust],
    clock: Callable[[], datetime],
    peer: LiveOwnerStatusPeer | None,
    *,
    user_home: Path,
) -> LocalOwnerStatus:
    antigravity = (config.antigravity, user_home) if config.antigravity is not None else None
    balances = LocalSubscriptionBalances(
        home, config.node, uid, config.subscription_balances, clock, antigravity=antigravity
    )
    bound = None if peer is None else replace(peer, local_balances=balances.read)
    return LocalOwnerStatus(
        config.node, read_trust, clock, bound, balances.read, balances.refresh_loop
    )
