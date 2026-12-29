from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import logging
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlparse

import httpx

from base.api_contracts.host.capabilities.agent.self_capability import (
    INBOX_MESSAGE_EVENT_TYPE,
    INBOX_MESSAGE_RECEIVED_EVENT_NAME,
)
from base.db.sqlite.schema import SchemaVersionError
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from ._validation import McpEventParams
from .webhook_target import UnresolvedWebhookHostError, WebhookTarget, resolve_webhook_target

_log = logging.getLogger(__name__)
_VERIFY_CACHE_TTL = timedelta(seconds=300)
# The reply to a verification only echoes the challenge.
_VERIFY_REPLY_BYTES = 64 << 10
# Webhooks of one subscription that wait for the one under way. An event can hold 256 KiB, and a
# receiver that hangs takes 90 seconds for each; the Inbox keeps what is dropped here.
_MAX_WAITING_WEBHOOKS = 100


def safe_url_host(raw_url: object) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return "<unknown>"
    try:
        return urlparse(raw_url.strip()).hostname or "<unknown>"
    except ValueError:
        return "<invalid>"


type _WaitingWebhooks = dict[str, deque[tuple[WebhookEvent, SubscriptionTarget]]]


class CallbackEndpointError(RuntimeError):
    def __init__(
        self, reason: Literal["timeout", "challenge_failed", "http_error"], message: str
    ) -> None:
        self.reason = reason
        super().__init__(message)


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
    event_type: str
    agent_uuid: str
    payload: Mapping[str, object]
    created_at: str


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
    client_id: str | None = None


@dataclass(slots=True)
class EventHub:
    clock: Callable[[], datetime]
    http_client: httpx.AsyncClient | None = None
    allow_loopback_webhooks: bool = False
    allow_fake_ip_webhooks: bool = False
    resolve_host: Callable[[str], Sequence[str]] | None = None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    retry_base_s: float = 0.5
    # From the first connection attempt to the end of the reply, for one verification or attempt.
    exchange_s: float = 30.0
    on_gone: Callable[[str], Awaitable[object] | object] | None = None
    mint_secret: Callable[[], str] | None = None
    _streams: dict[str, set[asyncio.Queue[None]]] = field(default_factory=dict)
    _pending_webhooks: asyncio.Queue[tuple[WebhookEvent, tuple[SubscriptionTarget, ...]]] = field(
        default_factory=asyncio.Queue
    )
    _verified_cache: dict[tuple[str, str], datetime] = field(default_factory=dict)

    @asynccontextmanager
    async def _client_session(self) -> AsyncGenerator[httpx.AsyncClient]:
        if self.http_client is not None:
            yield self.http_client
            return
        async with httpx.AsyncClient(trust_env=False) as client:
            yield client

    def nudge(self, key: str) -> None:
        for queue in self._streams.get(key, ()):
            if not queue.full():
                queue.put_nowait(None)

    def _notification(
        self, event_type: str, agent_uuid: str, payload: Mapping[str, object]
    ) -> WebhookEvent:
        event = WebhookEvent(
            event_type=event_type,
            agent_uuid=agent_uuid,
            payload=dict(payload),
            created_at=self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z"),
        )
        if event_type == INBOX_MESSAGE_EVENT_TYPE:
            self.nudge(agent_uuid)
        return event

    def subscribe_stream(self, key: str) -> asyncio.Queue[None]:
        queue: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        _ = self._streams.setdefault(key, set()).add(queue)
        return queue

    def unsubscribe_stream(self, key: str, queue: asyncio.Queue[None]) -> None:
        listeners = self._streams[key]
        listeners.remove(queue)
        if not listeners:
            del self._streams[key]

    async def publish(
        self,
        event_type: str,
        agent_uuid: str,
        payload: Mapping[str, object],
        targets: Sequence[SubscriptionTarget] = (),
    ) -> WebhookEvent:
        event = self._notification(event_type, agent_uuid, payload)
        await self.dispatch_webhooks(event, targets)
        return event

    def queue_webhook_publish(
        self,
        event_type: str,
        agent_uuid: str,
        payload: Mapping[str, object],
        targets: Sequence[SubscriptionTarget],
    ) -> WebhookEvent:
        event = self._notification(event_type, agent_uuid, payload)
        if targets:
            self._pending_webhooks.put_nowait((event, tuple(targets)))
        return event

    async def run_webhook_worker(self, stop: asyncio.Event) -> None:
        """Deliver what is queued: in order for one subscription, side by side for different ones."""
        waiting: _WaitingWebhooks = {}
        async with asyncio.TaskGroup() as deliveries:
            while not stop.is_set():
                try:
                    event, targets = await asyncio.wait_for(
                        self._pending_webhooks.get(), timeout=0.5
                    )
                except TimeoutError:
                    continue
                for target in targets:
                    if not _matches_target(target, event):
                        continue
                    behind = waiting.get(target.id)
                    if behind is None:
                        waiting[target.id] = deque([(event, target)])
                        _ = deliveries.create_task(self._deliver_waiting(target.id, waiting, stop))
                    elif len(behind) < _MAX_WAITING_WEBHOOKS:
                        behind.append((event, target))
                    else:
                        _log.warning("Webhook dropped sub_id=%s: too many wait", target.id)

    async def _deliver_waiting(
        self, subscription_id: str, waiting: _WaitingWebhooks, stop: asyncio.Event
    ) -> None:
        mine = waiting[subscription_id]
        while mine and not stop.is_set():
            event, target = mine.popleft()
            try:
                await self._deliver_one_target(event, target)
            # Raised out of here, either one would cancel the deliveries of every other subscription.
            except (Exception, SchemaVersionError):
                _log.exception("Webhook delivery broke off sub_id=%s", subscription_id)
        del waiting[subscription_id]

    def _require_mint_secret(self) -> str:
        if self.mint_secret is None:
            raise RuntimeError("EventHub.mint_secret must be injected for webhook operations")
        return self.mint_secret()

    async def _post_verification(
        self,
        *,
        endpoint: WebhookTarget,
        secret: str,
        subscription_id: str,
        now: datetime,
    ) -> None:
        host = safe_url_host(endpoint.url)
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
                response = await endpoint.post(
                    client,
                    content=body,
                    headers=headers,
                    deadline_s=self.exchange_s,
                    reply_limit=_VERIFY_REPLY_BYTES,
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
        except (ValueError, TypeError, RecursionError) as exc:
            _log.warning(
                "Webhook verification invalid JSON sub_id=%s host=%s",
                subscription_id,
                host,
            )
            raise CallbackEndpointError(
                "challenge_failed", "Webhook verification response was not valid JSON"
            ) from exc
        echoed = parsed.get("challenge") if is_object_dict(parsed) else None
        if (
            not isinstance(echoed, str)
            or not echoed.isascii()
            or not hmac.compare_digest(echoed, challenge)
        ):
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
            endpoint = await asyncio.to_thread(
                resolve_webhook_target,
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
            endpoint=endpoint,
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

    async def _delivery_endpoint(
        self, subscription_id: str, url: str
    ) -> WebhookTarget | Literal["stop", "retry"]:
        try:
            return await asyncio.to_thread(
                resolve_webhook_target,
                url,
                allow_loopback=self.allow_loopback_webhooks,
                allow_fake_ip=self.allow_fake_ip_webhooks,
                resolve_host=self.resolve_host,
            )
        except ValueError as exc:
            _log.warning(
                "Webhook delivery has no address sub_id=%s host=%s: %s",
                subscription_id,
                safe_url_host(url),
                exc,
            )
            return "retry" if isinstance(exc, UnresolvedWebhookHostError) else "stop"

    def _prepare_delivery(
        self, event: WebhookEvent, target: SubscriptionTarget
    ) -> tuple[str, str, str, bytes, str | None] | None:
        now = self.clock().astimezone(UTC)
        expires_dt = _parse_iso_utc(target.expires_at)
        if expires_dt is not None and expires_dt <= now:
            return None
        if not target.hmac_secret or not target.webhook_url:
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
        endpoint: WebhookTarget,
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
        host = safe_url_host(endpoint.url)
        try:
            response = await endpoint.post(
                client, content=body, headers=headers, deadline_s=self.exchange_s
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

    async def _deliver_one_target(self, event: WebhookEvent, target: SubscriptionTarget) -> None:
        prepared = self._prepare_delivery(event, target)
        if prepared is None:
            return
        url, secret, event_id, body, active_prev = prepared
        # Not shared between targets: a pool knows a connection by its address, and two names at one
        # address must not share the TLS session that was checked for one of them.
        async with self._client_session() as client:
            for attempt in range(3):
                endpoint = await self._delivery_endpoint(target.id, url)
                if isinstance(endpoint, WebhookTarget):
                    outcome = await self._post_attempt(
                        client,
                        target_id=target.id,
                        endpoint=endpoint,
                        secret=secret,
                        event_id=event_id,
                        body=body,
                        active_prev=active_prev,
                    )
                else:
                    outcome = endpoint
                if outcome != "retry":
                    return
                if attempt < 2:
                    await self.sleep(self.retry_base_s * float(1 << attempt))

    async def dispatch_webhooks(
        self, event: WebhookEvent, targets: Sequence[SubscriptionTarget]
    ) -> None:
        for target in targets:
            if _matches_target(target, event):
                await self._deliver_one_target(event, target)
