from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import socket
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urlparse

import httpx

_log = logging.getLogger(__name__)
_MAX_BUFFER_SIZE = 500


def _is_disallowed_ip(raw_ip: str, *, allow_loopback: bool) -> bool:
    addr = ipaddress.ip_address(raw_ip)
    if addr.is_loopback:
        return not allow_loopback
    return (
        addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _default_resolve_host(hostname: str) -> Sequence[str]:
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    results: list[str] = []
    for _family, _kind, _proto, _canon, sockaddr in infos:
        if sockaddr:
            host = sockaddr[0]
            if isinstance(host, str):
                results.append(host)
    return tuple(dict.fromkeys(results))


def _is_access(scheme: str, *, allow_loopback: bool, is_loopback_name: bool) -> bool:
    return scheme == "https" or (scheme == "http" and allow_loopback and is_loopback_name)


def validate_webhook_url(
    url: str,
    *,
    allow_loopback: bool = False,
    resolve_host: Callable[[str], Sequence[str]] | None = None,
) -> str:
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.casefold()
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Webhook URL requires a host")
    is_loopback_name = hostname.casefold() in {"localhost", "127.0.0.1", "::1"}
    if not _is_access(scheme, allow_loopback=allow_loopback, is_loopback_name=is_loopback_name):
        raise ValueError("Webhook URL must use https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Webhook URL must not embed credentials")

    try:
        ip_literal = ipaddress.ip_address(hostname)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if _is_disallowed_ip(str(ip_literal), allow_loopback=allow_loopback):
            raise ValueError(f"Webhook IP address is forbidden: {hostname}")
        return url.strip()

    resolver = _default_resolve_host if resolve_host is None else resolve_host
    try:
        resolved = resolver(hostname)
    except OSError as exc:
        raise ValueError(f"Unable to resolve webhook host {hostname!r}") from exc
    if not resolved:
        raise ValueError(f"Webhook host resolved to no addresses: {hostname!r}")
    for candidate in resolved:
        if _is_disallowed_ip(candidate, allow_loopback=allow_loopback):
            raise ValueError(f"Webhook host {hostname!r} resolved to forbidden IP {candidate}")
    return url.strip()


def sign_webhook_payload(secret: str, timestamp: str, body: bytes) -> str:
    signed_input = f"{timestamp}.".encode() + body
    digest = hmac.new(secret.encode("utf-8"), signed_input, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@dataclass(frozen=True, slots=True)
class WebhookEvent:
    id: int
    event_type: str
    agent_uuid: str
    payload: Mapping[str, object]
    created_at: str

    def to_wire(self) -> dict[str, object]:
        return {
            "id": self.id,
            "event_type": self.event_type,
            "agent_uuid": self.agent_uuid,
            "payload": dict(self.payload),
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class SubscriptionTarget:
    id: str
    agent_uuid: str
    event_types: tuple[str, ...]
    delivery_mode: str
    webhook_url: str | None
    hmac_secret: str | None


@dataclass(slots=True)
class EventHub:
    clock: Callable[[], datetime]
    http_client: httpx.AsyncClient | None = None
    allow_loopback_webhooks: bool = False
    _next_id: int = 1
    _buffer: deque[WebhookEvent] = field(default_factory=lambda: deque(maxlen=_MAX_BUFFER_SIZE))
    _streams: dict[str, set[asyncio.Queue[WebhookEvent]]] = field(default_factory=dict)
    _pending_webhooks: asyncio.Queue[tuple[WebhookEvent, tuple[SubscriptionTarget, ...]]] = field(
        default_factory=asyncio.Queue
    )

    def record_event(
        self, event_type: str, agent_uuid: str, payload: Mapping[str, object]
    ) -> WebhookEvent:
        event = WebhookEvent(
            id=self._next_id,
            event_type=event_type,
            agent_uuid=agent_uuid,
            payload=dict(payload),
            created_at=self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z"),
        )
        self._next_id += 1
        self._buffer.append(event)
        for key in (agent_uuid, "*"):
            for queue in tuple(self._streams.get(key, ())):
                queue.put_nowait(event)
        return event

    def poll_since(
        self, agent_uuid: str | None, *, after_id: int = 0, limit: int = 50
    ) -> list[WebhookEvent]:
        clamped = max(1, min(limit, 500))
        results: list[WebhookEvent] = []
        for event in self._buffer:
            if event.id <= after_id:
                continue
            if agent_uuid is not None and event.agent_uuid != agent_uuid:
                continue
            results.append(event)
            if len(results) >= clamped:
                break
        return results

    def subscribe_stream(self, agent_uuid: str | None) -> tuple[str, asyncio.Queue[WebhookEvent]]:
        key = "*" if agent_uuid is None else agent_uuid
        queue: asyncio.Queue[WebhookEvent] = asyncio.Queue()
        _ = self._streams.setdefault(key, set()).add(queue)
        return key, queue

    def unsubscribe_stream(self, key: str, queue: asyncio.Queue[WebhookEvent]) -> None:
        listeners = self._streams.get(key)
        if listeners is not None:
            listeners.discard(queue)
            if not listeners:
                _ = self._streams.pop(key, None)

    async def publish(
        self,
        event_type: str,
        agent_uuid: str,
        payload: Mapping[str, object],
        targets: Sequence[SubscriptionTarget] = (),
    ) -> WebhookEvent:
        event = self.record_event(event_type, agent_uuid, payload)
        await self.dispatch_webhooks(event, targets)
        return event

    def queue_webhook_publish(
        self,
        event_type: str,
        agent_uuid: str,
        payload: Mapping[str, object],
        targets: Sequence[SubscriptionTarget],
    ) -> WebhookEvent:
        event = self.record_event(event_type, agent_uuid, payload)
        if targets:
            self._pending_webhooks.put_nowait((event, tuple(targets)))
        return event

    async def run_webhook_worker(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                event, targets = await asyncio.wait_for(self._pending_webhooks.get(), timeout=0.5)
            except TimeoutError:
                continue
            await self.dispatch_webhooks(event, targets)

    async def dispatch_webhooks(
        self, event: WebhookEvent, targets: Sequence[SubscriptionTarget]
    ) -> None:
        client = self.http_client
        if client is None or not targets:
            return
        body = json.dumps(event.to_wire(), separators=(",", ":"), sort_keys=True).encode("utf-8")
        timestamp = event.created_at
        for target in targets:
            if target.delivery_mode != "webhook" or not target.webhook_url:
                continue
            if target.agent_uuid not in {"*", event.agent_uuid}:
                continue
            if target.event_types and event.event_type not in target.event_types:
                continue
            headers = {
                "Content-Type": "application/json",
                "X-Meiva-Event-Id": str(event.id),
                "X-Meiva-Event-Type": event.event_type,
                "X-Meiva-Timestamp": timestamp,
            }
            if target.hmac_secret:
                headers["X-Meiva-Signature"] = sign_webhook_payload(
                    target.hmac_secret, timestamp, body
                )
            for attempt in range(2):
                try:
                    response = await client.post(
                        target.webhook_url,
                        content=body,
                        headers=headers,
                        follow_redirects=False,
                    )
                    if 200 <= response.status_code < 300:
                        break
                except httpx.HTTPError as exc:
                    _log.warning(
                        "Webhook delivery attempt %d failed for %s: %s",
                        attempt + 1,
                        target.id,
                        exc,
                    )
