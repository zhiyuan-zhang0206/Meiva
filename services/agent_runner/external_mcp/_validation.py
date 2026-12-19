from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Final

from base.api_contracts.self_capability import (
    INBOX_MESSAGE_RECEIVED_EVENT_NAME,
    InboxMessageEvent,
    InboxMessageEventTarget,
)
from base.host.boundary.json_values import is_object_dict

DEFAULT_SUBSCRIPTION_TTL_MS: Final[int] = 24 * 60 * 60 * 1000
MIN_SUBSCRIPTION_TTL_MS: Final[int] = 60_000
MAX_SUBSCRIPTION_TTL_MS: Final[int] = 30 * 24 * 60 * 60 * 1000
MAX_WEBHOOK_EVENT_BYTES: Final[int] = 256 * 1024


class McpArgs:
    @staticmethod
    def req_str(args: Mapping[str, object], key: str) -> str:
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Expected non-empty string for {key!r}")
        return value


class McpEventParams:
    @staticmethod
    def decode_secret(secret: str) -> bytes:
        if not secret.startswith("whsec_"):
            raise ValueError("Webhook delivery.secret must start with 'whsec_'")
        encoded = secret.removeprefix("whsec_")
        padded = encoded + ("=" * ((-len(encoded)) % 4))
        try:
            raw = base64.b64decode(padded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Webhook delivery.secret must have valid base64 payload") from exc
        if not 24 <= len(raw) <= 64:
            raise ValueError("Webhook delivery.secret must decode to 24..64 bytes")
        return raw

    @staticmethod
    def parse_arguments(raw_args: object) -> str | None:
        if raw_args is None:
            return None
        if not is_object_dict(raw_args):
            raise TypeError("events arguments must be an object")
        raw_uuid = raw_args.get("agent_uuid")
        if raw_uuid is None:
            unknown = set(raw_args) - set(InboxMessageEventTarget.model_fields)
            if unknown:
                raise ValueError(f"Unknown event argument keys: {sorted(unknown)}")
            return None
        target = InboxMessageEventTarget.model_validate(raw_args)
        stripped = target.agent_uuid.strip()
        return stripped if stripped else None

    @classmethod
    def parse_delivery(
        cls, raw_delivery: object, *, require_secret: bool
    ) -> tuple[str, str | None]:
        if not is_object_dict(raw_delivery):
            raise TypeError("delivery must be an object")
        mode = raw_delivery.get("mode")
        if mode != "webhook":
            raise ValueError("delivery.mode must be 'webhook'")
        raw_url = raw_delivery.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise ValueError("delivery.url must be a non-empty string")
        if not require_secret:
            return raw_url.strip(), None
        raw_secret = raw_delivery.get("secret")
        if not isinstance(raw_secret, str):
            raise TypeError("delivery.secret must be a string")
        _ = cls.decode_secret(raw_secret)
        return raw_url.strip(), raw_secret

    @staticmethod
    def parse_ttl(params: Mapping[str, object], now: datetime) -> str | None:
        if "ttlMs" not in params:
            granted_ms = DEFAULT_SUBSCRIPTION_TTL_MS
        else:
            raw_ttl = params["ttlMs"]
            if raw_ttl is None:
                return None
            if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, int):
                raise TypeError("ttlMs must be a positive integer or null")
            if raw_ttl <= 0:
                raise ValueError("ttlMs must be a positive integer")
            granted_ms = min(max(raw_ttl, MIN_SUBSCRIPTION_TTL_MS), MAX_SUBSCRIPTION_TTL_MS)
        expires_dt = now.astimezone(UTC) + timedelta(milliseconds=granted_ms)
        return expires_dt.isoformat().replace("+00:00", "Z")

    @staticmethod
    def subscription_id(
        principal: str, url: str, name: str, arguments: Mapping[str, object]
    ) -> str:
        canonical = json.dumps(
            {
                "principal": principal,
                "url": url,
                "name": name,
                "arguments": dict(arguments),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return f"sub_{hashlib.sha256(canonical).hexdigest()[:24]}"

    @classmethod
    def build_webhook_body(
        cls,
        event_id: str,
        timestamp: str,
        agent_uuid: str,
        payload: InboxMessageEvent | Mapping[str, object],
        *,
        max_bytes: int = MAX_WEBHOOK_EVENT_BYTES,
    ) -> bytes:
        event = (
            payload
            if isinstance(payload, InboxMessageEvent)
            else InboxMessageEvent.model_validate(payload)
        )
        if event.agent_uuid != agent_uuid:
            raise ValueError("Inbox webhook payload agent_uuid disagrees with its event target")
        encoded = _encode_envelope(event_id, timestamp, event)
        if len(encoded) <= max_bytes:
            return encoded
        suffix = "... [truncated]"
        low, high = 0, len(event.content)
        best = _encode_envelope(event_id, timestamp, event.model_copy(update={"content": ""}))
        while low <= high:
            mid = (low + high) // 2
            candidate_text = event.content[:mid] + suffix if mid > 0 else ""
            candidate = _encode_envelope(
                event_id, timestamp, event.model_copy(update={"content": candidate_text})
            )
            if len(candidate) <= max_bytes:
                best = candidate
                low = mid + 1
            else:
                high = mid - 1
        return best


def _encode_envelope(
    event_id: str,
    timestamp: str,
    event: InboxMessageEvent,
) -> bytes:
    envelope: dict[str, object] = {
        "eventId": event_id,
        "name": INBOX_MESSAGE_RECEIVED_EVENT_NAME,
        "timestamp": timestamp,
        "data": event.model_dump(mode="json"),
        "cursor": None,
    }
    return json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
