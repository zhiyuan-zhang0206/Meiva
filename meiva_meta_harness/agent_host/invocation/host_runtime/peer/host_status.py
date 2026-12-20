from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.status import (
    LiveHostPeerObservation,
    LiveHostStatus,
    LiveSubscriptionBalances,
    SubscriptionBalance,
)
from meiva_meta_harness.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply

from ...peer_pull import PULL_TIMEOUT_S, PeerRead, pull
from ..config import HostConfig
from .listener import PeerRoute
from .subscription_balances import LocalSubscriptionBalances

HOST_STATUS_PEER_PATH = "/host-local/status-peer"
HOST_BALANCES_PEER_PATH = "/host-local/balances-peer"
HOST_STATUS_PACKET_LIMIT = 2_048
_BALANCES_REPLY_MAX = 32_768
type _Answer = tuple[int, bytes, str]
_JSON = "application/json"


class HostStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    """Status and balance reads use the listener's cluster bearer gate."""


class HostStatusAck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    ok: Literal[True]
    node: str
    harnesses: tuple[Harness, ...]


class PeerBalances(LiveSubscriptionBalances):
    node: str

    @model_validator(mode="after")
    def local_only(self) -> Self:
        if self.unavailable_hosts or any(entry.node != self.node for entry in self.entries):
            raise ValueError("Subscription reply contains nonlocal data")
        return self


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
        except (OSError, SQLiteError):
            return _error(503, "subscription balances are unavailable")
        result = PeerBalances(
            node=self.node, observed_at=self.clock(), entries=entries, unavailable_hosts=()
        )
        return 200, result.model_dump_json().encode(), _JSON


@dataclass(frozen=True, slots=True)
class HostStatusService:
    node: str
    known_hosts: frozenset[str]
    clock: Callable[[], datetime]
    peer: HostStatusPeer | None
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
        except (ValueError, OSError, NotCurrentHostError, SQLiteError):
            return _error(503, "subscription balances are unavailable")
        return 200, result.model_dump_json().encode(), _JSON

    async def _read_local(self) -> tuple[SubscriptionBalance, ...]:
        async with asyncio.timeout(PULL_TIMEOUT_S):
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


def _balance_probe(executable: Path | None, user_home: Path) -> tuple[Path, Path] | None:
    return None if executable is None else (executable, user_home)


def host_status(
    config: HostConfig,
    home: Path,
    uid: int,
    clock: Callable[[], datetime],
    peer: HostStatusPeer | None,
    *,
    user_home: Path,
    environ: Mapping[str, str] | None = None,
    on_persist_balance: Callable[[SubscriptionBalance], None] | None = None,
    local_host_balances: Callable[[], tuple[SubscriptionBalance, ...]] | None = None,
) -> HostStatusService:
    balances = LocalSubscriptionBalances(
        home,
        config.node,
        uid,
        config.subscription_balances,
        clock,
        antigravity=_balance_probe(config.antigravity, user_home),
        codex=_balance_probe(config.codex, user_home),
        claude=config.claude,
        environ={} if environ is None else environ,
        on_persist=on_persist_balance,
    )
    local_reader = (
        balances.read
        if local_host_balances is None
        else lambda: _merge_local_sources(config.node, balances.read, local_host_balances, clock)
    )
    bound = (
        None
        if peer is None
        else replace(
            peer,
            local_balances=local_reader,
            harnesses=tuple(map(Harness, config.available_harnesses())),
        )
    )
    known_hosts = frozenset({config.node, *(() if config.peer is None else config.peer.endpoints)})
    return HostStatusService(
        config.node,
        known_hosts,
        clock,
        bound,
        local_reader,
        balances.refresh_loop,
    )
