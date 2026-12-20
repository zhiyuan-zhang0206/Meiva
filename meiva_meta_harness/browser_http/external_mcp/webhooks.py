from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import socket
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlparse

import httpx

from base.api_contracts.host.self_capability import (
    INBOX_MESSAGE_EVENT_TYPE,
    INBOX_MESSAGE_RECEIVED_EVENT_NAME,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from ._validation import McpEventParams

_log = logging.getLogger(__name__)
_MAX_BUFFER_SIZE = 500
_VERIFY_CACHE_TTL = timedelta(seconds=300)
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def safe_url_host(raw_url: object) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return "<unknown>"
    try:
        return urlparse(raw_url.strip()).hostname or "<unknown>"
    except ValueError:
        return "<invalid>"


class CallbackEndpointError(RuntimeError):
    def __init__(
        self, reason: Literal["timeout", "challenge_failed", "http_error"], message: str
    ) -> None:
        self.reason = reason
        super().__init__(message)


def _is_disallowed_ip(raw_ip: str, *, allow_loopback: bool, allow_fake_ip: bool = False) -> bool:
    addr = ipaddress.ip_address(raw_ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return not allow_loopback
    if allow_fake_ip and isinstance(addr, ipaddress.IPv4Address) and addr in _FAKE_IP_NET:
        return False
    return (
        addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or (isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET)
        or not addr.is_global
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
    allow_fake_ip: bool = False,
    resolve_host: Callable[[str], Sequence[str]] | None = None,
) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.casefold()
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Webhook URL requires a host")
    is_loopback_name = hostname.casefold() in {"localhost", "127.0.0.1", "::1"}
    if not _is_access(scheme, allow_loopback=allow_loopback, is_loopback_name=is_loopback_name):
        raise ValueError("Webhook URL must use https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Webhook URL must not embed credentials")
    if parsed.fragment:
        raise ValueError("Webhook URL must not contain a fragment")

    try:
        ip_literal = ipaddress.ip_address(hostname)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if _is_disallowed_ip(str(ip_literal), allow_loopback=allow_loopback, allow_fake_ip=False):
            raise ValueError(f"Webhook IP address is forbidden: {hostname}")
        return cleaned

    resolver = _default_resolve_host if resolve_host is None else resolve_host
    try:
        resolved = resolver(hostname)
    except OSError as exc:
        raise ValueError(f"Unable to resolve webhook host {hostname!r}") from exc
    if not resolved:
        raise ValueError(f"Webhook host resolved to no addresses: {hostname!r}")
    for candidate in resolved:
        if _is_disallowed_ip(candidate, allow_loopback=allow_loopback, allow_fake_ip=allow_fake_ip):
            raise ValueError(f"Webhook host {hostname!r} resolved to forbidden IP {candidate}")
    return cleaned


def sign_webhook_payload(
    secret: str,
    event_id: str,
    timestamp: str,
    body: bytes,
    *,
    prev_secret: str | None = None,
) -> str:
    def _sign_one(raw_secret: str) -> str:
        key = McpEventParams.decode_secret(raw_secret)
        signed_input = f"{event_id}.{timestamp}.".encode() + body
        digest = hmac.new(key, signed_input, hashlib.sha256).digest()
        return f"v1,{base64.b64encode(digest).decode('ascii')}"

    signatures = [_sign_one(secret)]
    if prev_secret is not None:
        signatures.append(_sign_one(prev_secret))
    return " ".join(signatures)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _matches_target(target: SubscriptionTarget, event: WebhookEvent) -> bool:
    if target.delivery_mode != "webhook" or not target.webhook_url:
        return False
    if target.agent_uuid not in {"*", event.agent_uuid}:
        return False
    if not target.event_types:
        return True
    if event.event_type in target.event_types:
        return True
    return (
        event.event_type == INBOX_MESSAGE_EVENT_TYPE
        and INBOX_MESSAGE_RECEIVED_EVENT_NAME in target.event_types
    )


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
    expires_at: str | None = None
    prev_hmac_secret: str | None = None
    prev_secret_until: str | None = None


@dataclass(slots=True)
class EventHub:
    clock: Callable[[], datetime]
    http_client: httpx.AsyncClient | None = None
    allow_loopback_webhooks: bool = False
    allow_fake_ip_webhooks: bool = False
    resolve_host: Callable[[str], Sequence[str]] | None = None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    retry_base_s: float = 0.5
    on_gone: Callable[[str], Awaitable[object] | object] | None = None
    mint_secret: Callable[[], str] | None = None
    _next_id: int = 1
    _buffer: deque[WebhookEvent] = field(default_factory=lambda: deque(maxlen=_MAX_BUFFER_SIZE))
    _streams: dict[str, set[asyncio.Queue[WebhookEvent]]] = field(default_factory=dict)
    _pending_webhooks: asyncio.Queue[tuple[WebhookEvent, tuple[SubscriptionTarget, ...]]] = field(
        default_factory=asyncio.Queue
    )
    _verified_cache: dict[tuple[str, str], datetime] = field(default_factory=dict)

    @asynccontextmanager
    async def _client_session(self) -> AsyncGenerator[httpx.AsyncClient]:
        if self.http_client is not None:
            yield self.http_client
            return
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            yield client

    def record_event(
        self,
        event_type: str,
        agent_uuid: str,
        payload: Mapping[str, object],
        *,
        stream_only: bool = False,
    ) -> WebhookEvent:
        event = WebhookEvent(
            id=self._next_id,
            event_type=event_type,
            agent_uuid=agent_uuid,
            payload=dict(payload),
            created_at=self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z"),
        )
        if not stream_only:
            self._next_id += 1
            self._buffer.append(event)
        for key in (agent_uuid,) if stream_only else (agent_uuid, "*"):
            for queue in tuple(self._streams.get(key, ())):
                if not queue.full():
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

    def subscribe_stream(
        self, agent_uuid: str | None, *, coalesce: bool = False
    ) -> tuple[str, asyncio.Queue[WebhookEvent]]:
        key = "*" if agent_uuid is None else agent_uuid
        queue: asyncio.Queue[WebhookEvent] = asyncio.Queue(maxsize=int(coalesce))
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

    def _require_mint_secret(self) -> str:
        if self.mint_secret is None:
            raise RuntimeError("EventHub.mint_secret must be injected for webhook operations")
        return self.mint_secret()

    async def _post_verification(
        self,
        *,
        validated_url: str,
        secret: str,
        subscription_id: str,
        now: datetime,
    ) -> None:
        host = safe_url_host(validated_url)
        challenge = self._require_mint_secret()
        msg_id = f"msg_verification_{self._require_mint_secret()}"
        timestamp = str(int(now.timestamp()))
        body = json.dumps(
            {"type": "verification", "challenge": challenge}, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "webhook-id": msg_id,
            "webhook-timestamp": timestamp,
            "webhook-signature": sign_webhook_payload(secret, msg_id, timestamp, body),
            "X-MCP-Subscription-Id": subscription_id,
        }
        _log.warning("Webhook verification start sub_id=%s host=%s", subscription_id, host)
        try:
            async with self._client_session() as client:
                response = await client.post(
                    validated_url,
                    content=body,
                    headers=headers,
                    follow_redirects=False,
                    timeout=10.0,
                )
        except httpx.TimeoutException as exc:
            _log.warning(
                "Webhook verification timeout sub_id=%s host=%s error_type=%s",
                subscription_id,
                host,
                type(exc).__name__,
            )
            raise CallbackEndpointError(
                "timeout", f"Webhook verification timed out: {type(exc).__name__}"
            ) from exc
        except (httpx.HTTPError, OSError) as exc:
            _log.warning(
                "Webhook verification error sub_id=%s host=%s error_type=%s",
                subscription_id,
                host,
                type(exc).__name__,
            )
            raise CallbackEndpointError(
                "http_error", f"Webhook verification failed: {type(exc).__name__}"
            ) from exc
        _log.warning(
            "Webhook verification response sub_id=%s host=%s status=%d",
            subscription_id,
            host,
            response.status_code,
        )
        if not 200 <= response.status_code < 300:
            raise CallbackEndpointError(
                "http_error", f"Webhook verification returned HTTP {response.status_code}"
            )
        try:
            parsed = object_of(response.json)
        except (ValueError, TypeError) as exc:
            _log.warning(
                "Webhook verification invalid JSON sub_id=%s host=%s",
                subscription_id,
                host,
            )
            raise CallbackEndpointError(
                "challenge_failed", "Webhook verification response was not valid JSON"
            ) from exc
        echoed = parsed.get("challenge") if is_object_dict(parsed) else None
        if not isinstance(echoed, str) or not hmac.compare_digest(echoed, challenge):
            _log.warning(
                "Webhook verification challenge mismatch sub_id=%s host=%s",
                subscription_id,
                host,
            )
            raise CallbackEndpointError(
                "challenge_failed", "Webhook verification challenge did not match"
            )
        _log.warning("Webhook verification ok sub_id=%s host=%s", subscription_id, host)

    async def verify_webhook_endpoint(
        self,
        *,
        principal: str,
        url: str,
        secret: str,
        subscription_id: str,
        resolve_host: Callable[[str], Sequence[str]] | None = None,
    ) -> None:
        now = self.clock().astimezone(UTC)
        cache_key = (principal, url)
        cached_until = self._verified_cache.get(cache_key)
        if cached_until is not None and cached_until > now:
            _log.warning(
                "Webhook verification cache hit sub_id=%s host=%s",
                subscription_id,
                safe_url_host(url),
            )
            return
        effective_resolver = resolve_host or self.resolve_host
        try:
            validated_url = validate_webhook_url(
                url,
                allow_loopback=self.allow_loopback_webhooks,
                allow_fake_ip=self.allow_fake_ip_webhooks,
                resolve_host=effective_resolver,
            )
        except ValueError as exc:
            _log.warning(
                "Webhook verification SSRF rejected sub_id=%s host=%s reason=%s",
                subscription_id,
                safe_url_host(url),
                exc,
            )
            raise CallbackEndpointError("http_error", str(exc)) from exc
        await self._post_verification(
            validated_url=validated_url,
            secret=secret,
            subscription_id=subscription_id,
            now=now,
        )
        self._verified_cache[cache_key] = now + _VERIFY_CACHE_TTL

    async def _handle_gone(self, subscription_id: str) -> None:
        if self.on_gone is None:
            return
        res = self.on_gone(subscription_id)
        if inspect.isawaitable(res):
            await res

    def _prepare_delivery(
        self, event: WebhookEvent, target: SubscriptionTarget
    ) -> tuple[str, str, str, bytes, str | None] | None:
        now = self.clock().astimezone(UTC)
        expires_dt = _parse_iso_utc(target.expires_at)
        if expires_dt is not None and expires_dt <= now:
            return None
        if not target.hmac_secret or not target.webhook_url:
            return None
        if (
            not self.allow_loopback_webhooks
            or self.resolve_host is not None
            or self.allow_fake_ip_webhooks
        ):
            try:
                _ = validate_webhook_url(
                    target.webhook_url,
                    allow_loopback=self.allow_loopback_webhooks,
                    allow_fake_ip=self.allow_fake_ip_webhooks,
                    resolve_host=self.resolve_host,
                )
            except ValueError as exc:
                _log.warning(
                    "Skipping webhook sub_id=%s host=%s due to SSRF check: %s",
                    target.id,
                    safe_url_host(target.webhook_url),
                    exc,
                )
                return None
        event_id = f"evt_{self._require_mint_secret()}"
        body = McpEventParams.build_webhook_body(
            event_id, event.created_at, event.agent_uuid, event.payload
        )
        prev_until = _parse_iso_utc(target.prev_secret_until)
        active_prev = (
            target.prev_hmac_secret
            if target.prev_hmac_secret and prev_until is not None and prev_until > now
            else None
        )
        return target.webhook_url, target.hmac_secret, event_id, body, active_prev

    async def _post_attempt(
        self,
        client: httpx.AsyncClient,
        *,
        target_id: str,
        url: str,
        secret: str,
        event_id: str,
        body: bytes,
        active_prev: str | None,
    ) -> Literal["ok", "stop", "retry"]:
        timestamp = str(int(self.clock().astimezone(UTC).timestamp()))
        headers = {
            "Content-Type": "application/json",
            "webhook-id": event_id,
            "webhook-timestamp": timestamp,
            "webhook-signature": sign_webhook_payload(
                secret, event_id, timestamp, body, prev_secret=active_prev
            ),
            "X-MCP-Subscription-Id": target_id,
        }
        host = safe_url_host(url)
        try:
            response = await client.post(
                url, content=body, headers=headers, follow_redirects=False, timeout=10.0
            )
        except httpx.HTTPError as exc:
            _log.warning(
                "Webhook delivery failed sub_id=%s host=%s event_id=%s error_type=%s",
                target_id,
                host,
                event_id,
                type(exc).__name__,
            )
            return "retry"
        if 200 <= response.status_code < 300:
            _log.warning(
                "Webhook delivery ok sub_id=%s host=%s event_id=%s status=%d",
                target_id,
                host,
                event_id,
                response.status_code,
            )
            return "ok"
        if response.status_code == 410:
            _log.warning(
                "Webhook delivery gone sub_id=%s host=%s event_id=%s status=410",
                target_id,
                host,
                event_id,
            )
            await self._handle_gone(target_id)
            return "stop"
        if response.status_code == 413 or (
            400 <= response.status_code < 500 and response.status_code not in {408, 429}
        ):
            _log.warning(
                "Webhook delivery stopped sub_id=%s host=%s event_id=%s status=%d",
                target_id,
                host,
                event_id,
                response.status_code,
            )
            return "stop"
        _log.warning(
            "Webhook delivery retry sub_id=%s host=%s event_id=%s status=%d",
            target_id,
            host,
            event_id,
            response.status_code,
        )
        return "retry"

    async def _deliver_one_target(
        self, client: httpx.AsyncClient, event: WebhookEvent, target: SubscriptionTarget
    ) -> None:
        prepared = self._prepare_delivery(event, target)
        if prepared is None:
            return
        url, secret, event_id, body, active_prev = prepared
        for attempt in range(3):
            outcome = await self._post_attempt(
                client,
                target_id=target.id,
                url=url,
                secret=secret,
                event_id=event_id,
                body=body,
                active_prev=active_prev,
            )
            if outcome != "retry":
                return
            if attempt < 2:
                await self.sleep(self.retry_base_s * float(1 << attempt))

    async def dispatch_webhooks(
        self, event: WebhookEvent, targets: Sequence[SubscriptionTarget]
    ) -> None:
        matching = [target for target in targets if _matches_target(target, event)]
        if not matching:
            return
        async with self._client_session() as client:
            for target in matching:
                await self._deliver_one_target(client, event, target)
