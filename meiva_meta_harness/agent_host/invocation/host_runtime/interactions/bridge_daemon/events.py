"""Transactional event replay and the contiguous Bridge watermark."""

from hashlib import sha256
from itertools import pairwise
from sqlite3 import Connection, IntegrityError

from base.api_contracts.external_bridge.wire import BridgeArp, BridgeBinding, BridgeEvent
from base.api_contracts.harness.arp.events import is_droppable
from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError

from .projection import apply_projection


def event_watermark(conn: Connection, binding: BridgeBinding) -> int:
    row = object_of(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM host_bridge_event "
            "WHERE binding_id = ? AND generation = ?",
            (binding.binding_id, binding.generation),
        ).fetchone
    )
    match row:
        case (int() as watermark,):
            return watermark
        case _:
            raise ValueError("Malformed Bridge event watermark")


def _insert_event(
    conn: Connection, binding: BridgeBinding, event: BridgeEvent, digest: bytes
) -> None:
    payload = event.payload
    arp = (
        payload.model_dump_json()
        if isinstance(payload, BridgeArp) and not is_droppable(payload.event)
        else None
    )
    _ = conn.execute(
        """
        INSERT INTO host_bridge_event (binding_id, generation, seq, event_id, digest, arp_event)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (binding.binding_id, binding.generation, event.seq, event.event_id, digest, arp),
    )
    apply_projection(conn, binding, event)


def _stored_event(conn: Connection, binding: BridgeBinding, seq: int) -> object:
    return object_of(
        conn.execute(
            "SELECT event_id, digest FROM host_bridge_event "
            "WHERE binding_id = ? AND generation = ? AND seq = ?",
            (binding.binding_id, binding.generation, seq),
        ).fetchone
    )


def _append(
    conn: Connection, binding: BridgeBinding, event: BridgeEvent, watermark: int, committed: int
) -> int:
    if (event.binding_id, event.generation) != (binding.binding_id, binding.generation):
        raise BridgeRequestError(
            409,
            "generation_conflict",
            "Bridge event binding or generation differs from its batch",
            watermark=committed,
        )
    if event.seq > watermark + 1:
        raise BridgeRequestError(
            409,
            "event_gap",
            "Bridge event sequence has a gap; resume after the watermark",
            watermark=committed,
        )
    digest = sha256(event.model_dump_json().encode()).digest()
    if event.seq <= watermark:
        if _stored_event(conn, binding, event.seq) != (event.event_id, digest):
            raise BridgeRequestError(
                409,
                "event_conflict",
                "Bridge event differs from the committed event",
                watermark=committed,
            )
        return watermark
    try:
        _insert_event(conn, binding, event, digest)
    except (IntegrityError, ValueError) as error:
        raise BridgeRequestError(
            409,
            "event_conflict",
            "Bridge event ID or projection position conflicts",
            watermark=committed,
        ) from error
    return event.seq


def append_events(
    conn: Connection, binding: BridgeBinding, events: list[BridgeEvent]
) -> tuple[int, bool]:
    committed = watermark = event_watermark(conn, binding)
    for previous, current in pairwise(events):
        if current.seq != previous.seq + 1:
            raise BridgeRequestError(
                409,
                "event_gap",
                "Bridge batch is not contiguous; resume after the watermark",
                watermark=committed,
            )
    for event in events:
        watermark = _append(conn, binding, event, watermark, committed)
    return watermark, watermark != committed
