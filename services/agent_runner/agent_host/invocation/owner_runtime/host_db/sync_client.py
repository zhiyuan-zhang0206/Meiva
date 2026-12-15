from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import httpx

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import post_peer_bytes

from .migrate import host_db_connection
from .outbox import (
    DEFAULT_OUTBOX_BATCH_LIMIT,
    AppliedExternalInbox,
    OutboxEvent,
    apply_peer_sync_batch,
    mark_peer_unreachable,
    read_peer_cursor,
)
from .summaries import RosterRevisionHub
from .sync_route import HOST_SYNC_MAX_RESPONSE_BYTES, HOST_SYNC_PATH

_log = logging.getLogger(__name__)
_MAX_PAGES_PER_POLL: Final[int] = 20


@dataclass(frozen=True, slots=True)
class PeerSyncTarget:
    host: str
    endpoint: httpx.URL


def _format_utc(now: datetime) -> str:
    return now.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_sync_response(raw: bytes) -> tuple[str, tuple[OutboxEvent, ...], int]:
    parsed = object_of(json.loads, raw.decode("utf-8"))
    if not is_object_dict(parsed):
        raise TypeError("host-sync response must be a JSON object")
    host = parsed.get("host")
    raw_events = parsed.get("events")
    head_seq = parsed.get("head_seq")
    if not isinstance(host, str) or not host:
        raise ValueError("host-sync response missing valid host")
    if not is_object_list(raw_events):
        raise TypeError("host-sync response events must be a list")
    if isinstance(head_seq, bool) or not isinstance(head_seq, int) or head_seq < 0:
        raise ValueError("host-sync response head_seq must be a non-negative integer")
    events: list[OutboxEvent] = []
    for item in raw_events:
        if not is_object_dict(item):
            raise TypeError("host-sync event entry must be an object")
        events.append(OutboxEvent.from_wire(item))
    return host, tuple(events), head_seq


@dataclass(slots=True)
class HostSyncClient:
    db_path: Path
    local_host: str
    peers: tuple[PeerSyncTarget, ...]
    client: httpx.AsyncClient
    clock: Callable[[], datetime]
    bearer_token: str | None = None
    resolve_endpoint: Callable[[httpx.URL], Awaitable[httpx.URL]] | None = None
    poll_interval_s: float = 2.0
    request_timeout_s: float = 2.5
    batch_limit: int = DEFAULT_OUTBOX_BATCH_LIMIT
    db_timeout_s: float = 5.0
    on_change: Callable[[str, int], Awaitable[None] | None] | None = None
    on_external_inbox: Callable[[Sequence[AppliedExternalInbox]], Awaitable[None] | None] | None = (
        None
    )
    hub: RosterRevisionHub | None = None
    _last_reachable: dict[str, bool] = field(default_factory=dict, init=False, repr=False)

    def _read_cursor_seq(self, peer_host: str) -> int:
        with host_db_connection(self.db_path, timeout_s=self.db_timeout_s, read_only=True) as conn:
            return read_peer_cursor(conn, peer_host).last_seq

    def _apply_batch(
        self,
        *,
        peer_host: str,
        events: tuple[OutboxEvent, ...],
        latest_seq: int,
        observed_at: str,
    ) -> tuple[int, tuple[AppliedExternalInbox, ...]]:
        inbox_items: list[AppliedExternalInbox] = []
        with host_db_connection(self.db_path, timeout_s=self.db_timeout_s) as conn:
            applied = apply_peer_sync_batch(
                conn,
                peer_host=peer_host,
                events=events,
                latest_seq=latest_seq,
                observed_at=observed_at,
                applied_inbox=inbox_items,
            )
        return applied, tuple(inbox_items)

    def _mark_unreachable(self, *, peer_host: str, observed_at: str) -> None:
        with host_db_connection(self.db_path, timeout_s=self.db_timeout_s) as conn:
            mark_peer_unreachable(conn, peer_host=peer_host, observed_at=observed_at)

    def _record_reachability_transition(self, peer_host: str, *, reachable: bool) -> None:
        previous = self._last_reachable.get(peer_host)
        if previous is reachable:
            return
        self._last_reachable[peer_host] = reachable
        if reachable and previous is False:
            _log.info("Host sync peer %s reconnected", peer_host)
        elif not reachable and previous is not False:
            _log.debug("Host sync peer %s unreachable", peer_host)

    async def _emit_synced_inbox(self, items: Sequence[AppliedExternalInbox]) -> None:
        if items and self.on_external_inbox is not None:
            result = self.on_external_inbox(items)
            if inspect.isawaitable(result):
                await result

    async def sync_peer_once(self, target: PeerSyncTarget) -> int:
        total_applied = 0
        synced_inbox: list[AppliedExternalInbox] = []
        since_seq = await asyncio.to_thread(self._read_cursor_seq, target.host)
        try:
            endpoint = target.endpoint
            if self.resolve_endpoint is not None:
                endpoint = await asyncio.wait_for(
                    self.resolve_endpoint(endpoint), timeout=self.request_timeout_s
                )
            url = endpoint.copy_with(path=HOST_SYNC_PATH, query=None, fragment=None)
            for _ in range(_MAX_PAGES_PER_POLL):
                request_bytes = json.dumps(
                    {"since_seq": since_seq, "limit": self.batch_limit},
                    separators=(",", ":"),
                ).encode("utf-8")
                reply_bytes = await asyncio.wait_for(
                    post_peer_bytes(
                        self.client,
                        url,
                        request_bytes,
                        limit=HOST_SYNC_MAX_RESPONSE_BYTES,
                        bearer_token=self.bearer_token,
                        peer_host=self.local_host,
                    ),
                    timeout=self.request_timeout_s,
                )
                _, events, head_seq = _parse_sync_response(reply_bytes)
                next_seq = events[-1].seq if events else max(since_seq, head_seq)
                observed_at = _format_utc(self.clock())
                applied, page_inbox = await asyncio.to_thread(
                    self._apply_batch,
                    peer_host=target.host,
                    events=events,
                    latest_seq=next_seq,
                    observed_at=observed_at,
                )
                total_applied += applied
                synced_inbox.extend(page_inbox)
                since_seq = next_seq
                if len(events) < self.batch_limit or since_seq >= head_seq or not events:
                    break
        except (OSError, TimeoutError, ConnectionError, TypeError, ValueError, httpx.HTTPError):
            observed_at = _format_utc(self.clock())
            await asyncio.to_thread(
                self._mark_unreachable, peer_host=target.host, observed_at=observed_at
            )
            self._record_reachability_transition(target.host, reachable=False)
            await self._emit_synced_inbox(synced_inbox)
            return total_applied

        self._record_reachability_transition(target.host, reachable=True)
        await self._emit_synced_inbox(synced_inbox)
        if total_applied > 0:
            if self.hub is not None:
                _ = self.hub.publish()
            if self.on_change is not None:
                result = self.on_change(target.host, total_applied)
                if inspect.isawaitable(result):
                    await result
        return total_applied

    async def sync_all_once(self) -> dict[str, int]:
        if not self.peers:
            return {}
        counts = await asyncio.gather(*(self.sync_peer_once(target) for target in self.peers))
        return {target.host: count for target, count in zip(self.peers, counts, strict=True)}

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            _ = await self.sync_all_once()
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=self.poll_interval_s)
