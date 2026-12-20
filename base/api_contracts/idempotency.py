"""Caller operation-key validation shared by SDK and server boundaries."""

from __future__ import annotations

import re

USER_SEND_OPERATION_PREFIX = "node-send-v2:"
BROWSER_SEND_PREFIX = "web-send:"


_UUID4 = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
_BROWSER_SEND_ID = rf"{BROWSER_SEND_PREFIX}{_UUID4}"
BROWSER_SEND_ID_PATTERN = rf"^{_BROWSER_SEND_ID}$"
BROWSER_SEND_PATTERN = rf"^({_BROWSER_SEND_ID})(?::{_UUID4})?$"
_BROWSER_SEND = re.compile(BROWSER_SEND_PATTERN)


def browser_send_id(key: str | None) -> str | None:
    match = _BROWSER_SEND.fullmatch(key) if key is not None else None
    return match.group(1) if match is not None else None


def validate_idempotency_key(value: object) -> str:
    """Reject malformed supplied keys rather than minting another operation."""
    if not isinstance(value, str):
        raise TypeError("idempotency key must be a string")
    if not 1 <= len(value) <= 128:
        raise ValueError("idempotency key must contain 1 to 128 characters")
    return value
