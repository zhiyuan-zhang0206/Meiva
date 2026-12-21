"""Transactional Bridge event replay writing directly into Timeline v4 `timeline_items`."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import pairwise
from sqlite3 import Connection, IntegrityError
from threading import Lock
from uuid import UUID

from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBackgroundItem,
    BridgeBinding,
    BridgeEvent,
    BridgeProjection,
    BridgeProjectionReset,
    BridgeStatus,
)
from base.api_contracts.harness.arp.events import is_droppable
from base.api_contracts.harness.values import AttachedRunStatus
from base.host.boundary.untyped import object_of
from base.lm.harness.session import BackgroundItem, BackgroundKind
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError
from meiva_meta_harness.domain.timeline.mapping import timeline_item_write_from_item
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

_STORE = TimelineStoreV4()


def _to_background_item(entry: BridgeBackgroundItem) -> BackgroundItem:
    return BackgroundItem(
        kind=BackgroundKind(entry.kind),
        description=entry.description,
        until=entry.until,
        item_id=entry.item_id,
        started_at=entry.started_at,
        active_workers_count=entry.active_workers_count,
        scheduled_at=entry.scheduled_at,
    )


@dataclass(slots=True)
class BridgeBackgroundStore:
    """In-memory latest Bridge-reported background work per Agent binding generation."""

    _items: dict[UUID, tuple[str, int, tuple[BackgroundItem, ...]]] = field(default_factory=dict)
    _lock: Lock = field(default_factory=Lock)

    def update(
        self,
        binding: BridgeBinding,
        status: AttachedRunStatus,
        items: Sequence[BridgeBackgroundItem] | None,
    ) -> bool:
        next_items: tuple[BackgroundItem, ...] = (
            ()
            if status == "unavailable" or not items
            else tuple(_to_background_item(entry) for entry in items)
        )
        with self._lock:
            prev = self._items.get(binding.agent_uuid)
            if next_items:
                entry = (binding.binding_id, binding.generation, next_items)
                self._items[binding.agent_uuid] = entry
                return prev != entry
            _ = self._items.pop(binding.agent_uuid, None)
            return prev is not None

    def clear(self, agent: UUID, *, keep: tuple[str, int] | None = None) -> None:
        with self._lock:
            if keep is None:
                _ = self._items.pop(agent, None)
                return
            stored = self._items.get(agent)
            if stored is not None and (stored[0], stored[1]) != keep:
                _ = self._items.pop(agent, None)

    def pending_for(self, agent: UUID, *, now: float) -> tuple[BackgroundItem, ...]:
        with self._lock:
            stored = self._items.get(agent)
        if stored is None:
            return ()
        return tuple(item for item in stored[2] if item.pending_at(now))


def latest_applied_status(events: Sequence[BridgeEvent], before_seq: int) -> BridgeStatus | None:
    return next(
        (
            event.payload
            for event in reversed(events)
            if event.seq > before_seq and isinstance(event.payload, BridgeStatus)
        ),
        None,
    )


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


def read_projected_status(conn: Connection, binding_id: str, generation: int) -> AttachedRunStatus:
    row = object_of(
        conn.execute(
            "SELECT status FROM host_bridge_status WHERE binding_id = ? AND generation = ?",
            (binding_id, generation),
        ).fetchone
    )
    match row:
        case None:
            return "unavailable"
        case ("running",):
            return "running"
        case ("idle",):
            return "idle"
        case ("unavailable",):
            return "unavailable"
        case _:
            raise ValueError("Malformed Bridge status row")


def _apply_bridge_event(
    conn: Connection, binding: BridgeBinding, event: BridgeEvent
) -> TimelineItemV4 | None:
    key = (binding.binding_id, binding.generation)
    match event.payload:
        case BridgeArp():
            return None
        case BridgeProjection() as item:
            if item.item.kind not in {k.value for k in TimelineItemKind}:
                return None
            item_id = f"br:{binding.binding_id}:{item.provider_turn_id}:{item.provider_item_id}"
            status = (
                TimelineItemStatus.STREAMING
                if item.item.activity_pending
                else TimelineItemStatus.COMPLETED
            )
            return _STORE.upsert_item(
                conn,
                timeline_item_write_from_item(
                    item.item,
                    item_id=item_id,
                    turn_id=f"br:{binding.binding_id}:{item.provider_turn_id}",
                    status=status,
                    provider_turn_id=item.provider_turn_id,
                    reply_mode=(
                        "bridge"
                        if item.item.kind == TimelineItemKind.ASSISTANT_MESSAGE.value
                        else None
                    ),
                ),
            )
        case BridgeProjectionReset():
            return _STORE.upsert_item(
                conn,
                TimelineItemWrite(
                    item_id=f"br:{binding.binding_id}:reset:{event.seq}",
                    kind=TimelineItemKind.SYSTEM_NOTE,
                    status=TimelineItemStatus.COMPLETED,
                    note_type="platform_notice",
                    source="projection_reset",
                    show_timestamp=False,
                    payload="Bridge projection reset",
                    meta=TimelineItemMeta(source_ref=f"bridge:{binding.binding_id}:{event.seq}"),
                ),
            )
        case BridgeStatus(status=status):
            _ = conn.execute(
                """
                INSERT INTO host_bridge_status (binding_id, generation, status)
                VALUES (?, ?, ?) ON CONFLICT(binding_id, generation)
                DO UPDATE SET status = excluded.status
                """,
                (*key, status),
            )
            return None


def _insert_event(
    conn: Connection, binding: BridgeBinding, event: BridgeEvent, digest: bytes
) -> TimelineItemV4 | None:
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
    return _apply_bridge_event(conn, binding, event)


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
) -> tuple[int, TimelineItemV4 | None]:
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
        return watermark, None
    try:
        upserted = _insert_event(conn, binding, event, digest)
    except (IntegrityError, ValueError) as error:
        raise BridgeRequestError(
            409,
            "event_conflict",
            "Bridge event ID or projection position conflicts",
            watermark=committed,
        ) from error
    return event.seq, upserted


def append_events(
    conn: Connection, binding: BridgeBinding, events: list[BridgeEvent]
) -> tuple[int, bool]:
    watermark, changed, _ = append_events_with_items(conn, binding, events)
    return watermark, changed


def append_events_with_items(
    conn: Connection, binding: BridgeBinding, events: list[BridgeEvent]
) -> tuple[int, bool, tuple[TimelineItemV4, ...]]:
    committed = watermark = event_watermark(conn, binding)
    for previous, current in pairwise(events):
        if current.seq != previous.seq + 1:
            raise BridgeRequestError(
                409,
                "event_gap",
                "Bridge batch is not contiguous; resume after the watermark",
                watermark=committed,
            )
    upserted: list[TimelineItemV4] = []
    for event in events:
        watermark, item = _append(conn, binding, event, watermark, committed)
        if item is not None:
            upserted.append(item)
    return watermark, watermark != committed, tuple(upserted)
