from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Final

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from ..peer.listener import PeerRoute
from .migrate import host_db_connection
from .outbox import (
    DEFAULT_OUTBOX_BATCH_LIMIT,
    MAX_OUTBOX_BATCH_LIMIT,
    OutboxEvent,
    read_outbox_since,
)

HOST_SYNC_PATH: Final[str] = "/owner-local/host-sync"
HOST_SYNC_MAX_REQUEST_BYTES: Final[int] = 16 * 1024
HOST_SYNC_MAX_RESPONSE_BYTES: Final[int] = 4 * 1024 * 1024
_JSON: Final[str] = "application/json"


def _parse_sync_request(raw: bytes) -> tuple[int, int]:
    if not raw.strip():
        return 0, DEFAULT_OUTBOX_BATCH_LIMIT
    parsed = object_of(json.loads, raw.decode("utf-8"))
    if not is_object_dict(parsed):
        raise TypeError("host-sync request body must be a JSON object")
    raw_since = parsed.get("since_seq", 0)
    raw_limit = parsed.get("limit", DEFAULT_OUTBOX_BATCH_LIMIT)
    if isinstance(raw_since, bool) or not isinstance(raw_since, int) or raw_since < 0:
        raise ValueError("since_seq must be a non-negative integer")
    if (
        isinstance(raw_limit, bool)
        or not isinstance(raw_limit, int)
        or not (1 <= raw_limit <= MAX_OUTBOX_BATCH_LIMIT)
    ):
        raise ValueError(f"limit must be an integer between 1 and {MAX_OUTBOX_BATCH_LIMIT}")
    return raw_since, raw_limit


def _read_outbox_page(
    db_path: Path, *, since_seq: int, limit: int, timeout_s: float
) -> tuple[tuple[OutboxEvent, ...], int]:
    with host_db_connection(db_path, timeout_s=timeout_s, read_only=True) as conn:
        return read_outbox_since(conn, since_seq=since_seq, limit=limit)


def host_sync_peer_route(
    db_path: Path, *, local_host: str, timeout_s: float = 5.0
) -> PeerRoute:
    """Create the ``POST /owner-local/host-sync`` peer route serving ``host_sync_outbox``."""

    async def handler(raw: bytes) -> tuple[int, bytes, str]:
        try:
            since_seq, limit = _parse_sync_request(raw)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            return 400, b'{"error":"invalid host-sync request"}', _JSON
        events, head_seq = await asyncio.to_thread(
            _read_outbox_page,
            db_path,
            since_seq=since_seq,
            limit=limit,
            timeout_s=timeout_s,
        )
        body = json.dumps(
            {
                "host": local_host,
                "events": [event.to_wire() for event in events],
                "head_seq": head_seq,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        return 200, body, _JSON

    return PeerRoute(
        path=HOST_SYNC_PATH,
        handler=handler,
        limit=HOST_SYNC_MAX_REQUEST_BYTES,
    )
