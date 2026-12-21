"""Transactional Bridge event replay writing directly into Timeline v4 `timeline_items`."""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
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
    BridgeUsage,
    strip_staged_attachment_notice,
)
from base.api_contracts.harness.arp.commands import IMAGE_MIME_TYPES
from base.api_contracts.harness.arp.events import InputInContext, is_droppable
from base.api_contracts.harness.values import AttachedRunStatus, AttachmentInfo
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.harness.session import BackgroundItem, BackgroundKind
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from meiva_meta_harness.agent_host.invocation.provider.usage_record import price_usage_row
from meiva_meta_harness.agent_host.invocation.settlement.usage_rows import upsert_usage_rows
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
        working=entry.working,
        has_live_schedule=entry.has_live_schedule,
        has_live_background=entry.has_live_background,
        active_descendants_count=entry.active_descendants_count,
    )


def projected_status_from_bridge(event: BridgeStatus) -> AttachedRunStatus:
    """Map a Bridge status event to persisted foreground `host_bridge_status`.

    When `event.working` is provided, foreground status tracks it strictly
    unless the Bridge reports `"unavailable"`. Older Bridges omit `working` and
    fall back to `event.status`.
    """
    if event.status == "unavailable":
        return "unavailable"
    if event.working is not None:
        return "running" if event.working else "idle"
    return event.status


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


def default_bridge_prices() -> PriceBook:
    return PriceBook(load_archive(), {})


def latest_applied_status(events: Sequence[BridgeEvent], before_seq: int) -> BridgeStatus | None:
    return next(
        (
            event.payload
            for event in reversed(events)
            if event.seq > before_seq and isinstance(event.payload, BridgeStatus)
        ),
        None,
    )


def latest_applied_model(
    events: Sequence[BridgeEvent], before_seq: int
) -> tuple[str | None, str | None] | None:
    """Return the latest `(model, reasoning_effort)` update after `before_seq`, if any."""
    updated: tuple[str | None, str | None] | None = None
    for event in events:
        if event.seq <= before_seq or not isinstance(event.payload, BridgeStatus):
            continue
        status = event.payload
        if status.model is not None:
            updated = (status.model, status.reasoning_effort)
        elif status.reasoning_effort is not None:
            prev_model = updated[0] if updated is not None else None
            updated = (prev_model, status.reasoning_effort)
    return updated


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


def _existing_item_id(conn: Connection, item_id: str) -> bool:
    return (
        object_of(
            conn.execute("SELECT 1 FROM timeline_items WHERE item_id = ?", (item_id,)).fetchone
        )
        is not None
    )


def _has_image_attachment(attachments: tuple[AttachmentInfo, ...]) -> bool:
    return any(attachment.content_type in IMAGE_MIME_TYPES for attachment in attachments)


def _offer_match_kind(
    offered_content: str,
    meta_json: str,
    *,
    projected_payload: str,
    stripped_target: str,
    notice_stripped: str,
    has_notice: bool,
    has_projected_images: bool,
) -> str | None:
    attachments = TimelineItemMeta.model_validate_json(meta_json).attachments or ()
    has_attachments = bool(attachments)
    if has_projected_images and not _has_image_attachment(attachments):
        return None
    offered_stripped = offered_content.strip()
    if offered_content == projected_payload and (offered_stripped or has_attachments):
        return "exact"
    if (offered_stripped == stripped_target and (offered_stripped or has_attachments)) or (
        has_attachments and has_notice and offered_stripped == notice_stripped
    ):
        return "stripped"
    return None


def _match_unclaimed_inbox_id(
    conn: Connection,
    binding: BridgeBinding,
    projected_payload: str,
    *,
    has_projected_images: bool,
) -> int | None:
    rows = object_sequence(
        conn.execute(
            """
            SELECT o.inbox_id, o.content, t.meta_json
            FROM host_bridge_inbox_offer AS o
            JOIN timeline_items AS t ON t.inbox_id = o.inbox_id
            WHERE o.binding_id = ?
              AND o.generation = ?
              AND t.source_key IS NULL
              AND (
                  t.status = ?
                  OR EXISTS (
                      SELECT 1 FROM host_client_inbox_ack AS a
                      WHERE a.inbox_id = o.inbox_id
                        AND a.binding_id = ?
                        AND a.generation = ?
                  )
              )
            ORDER BY o.inbox_id ASC
            """,
            (
                binding.binding_id,
                binding.generation,
                TimelineItemStatus.PENDING.value,
                binding.binding_id,
                binding.generation,
            ),
        ).fetchall()
    )
    stripped_target = projected_payload.strip()
    notice_stripped, has_notice = strip_staged_attachment_notice(projected_payload)
    stripped_match: int | None = None
    for row in rows:
        match row:
            case (int() as inbox_id, str() as offered_content, str() as meta_json):
                kind = _offer_match_kind(
                    offered_content,
                    meta_json,
                    projected_payload=projected_payload,
                    stripped_target=stripped_target,
                    notice_stripped=notice_stripped,
                    has_notice=has_notice,
                    has_projected_images=has_projected_images,
                )
                if kind == "exact":
                    return inbox_id
                if kind == "stripped" and stripped_match is None:
                    stripped_match = inbox_id
            case _:
                raise ValueError("Malformed Bridge inbox offer reconciliation row")
    return stripped_match


def _reconcile_projected_input(
    conn: Connection,
    binding: BridgeBinding,
    item: BridgeProjection,
    item_id: str,
) -> tuple[bool, TimelineItemV4 | None]:
    """Reconcile a newly projected user-role input against the `inbox:<id>` row it was offered from.

    A provider transcript records every input the Bridge delivered as user-role text, including
    the `<system_note>` envelope of a peer, schedule or platform note. Who sent it is known only
    to the inbox row, so the projection completes that row (keeping its kind, note type and
    source) instead of becoming a second, human-looking `user_message`.

    Returns `(handled, updated_item)`. When `handled` is True, the caller must not insert a
    duplicate `br:...` row into `timeline_items`.
    """
    if item.item.kind != TimelineItemKind.USER_MESSAGE.value:
        return False, None
    # Proven-native items (e.g. Codex echoed no Meiva input key) must never be swallowed
    # into a Meiva inbox row. Image-bearing items only reconcile against inbox rows that
    # actually carry an image attachment.
    if item.item.source == "native":
        return False, None
    if _existing_item_id(conn, item_id):
        return False, None
    if _STORE.get_item_by_source_key(conn, item_id) is not None:
        return True, None
    matched_inbox_id = _match_unclaimed_inbox_id(
        conn,
        binding,
        item.item.payload,
        has_projected_images=bool(item.item.images),
    )
    if matched_inbox_id is None:
        return False, None
    existing = _STORE.get_item_by_inbox_id(conn, matched_inbox_id)
    if existing is None:
        return False, None
    meta = (
        existing.meta.model_copy(update={"provider_turn_id": item.provider_turn_id})
        if existing.meta.provider_turn_id is None
        else existing.meta
    )
    updated = _STORE.upsert_item(
        conn,
        TimelineItemWrite(
            item_id=existing.item_id,
            turn_id=existing.turn_id,
            parent_item_id=existing.parent_item_id,
            kind=existing.kind,
            status=TimelineItemStatus.COMPLETED,
            note_type=existing.note_type,
            note_harness=existing.note_harness,
            source=existing.source,
            show_timestamp=existing.show_timestamp,
            payload=existing.payload,
            body_state=existing.body_state,
            created_at=existing.created_at,
            started_at=existing.started_at,
            ended_at=existing.ended_at,
            inbox_id=existing.inbox_id,
            source_key=item_id,
            meta=meta,
        ),
        promote_to_tail=existing.status is TimelineItemStatus.PENDING,
    )
    return True, updated


def _complete_inbox_in_context(
    conn: Connection, binding: BridgeBinding, operation_id: str
) -> TimelineItemV4 | None:
    row = object_of(
        conn.execute(
            "SELECT inbox_id FROM host_client_inbox_ack "
            "WHERE binding_id = ? AND generation = ? AND operation_id = ?",
            (binding.binding_id, binding.generation, operation_id),
        ).fetchone
    )
    match row:
        case (int() as inbox_id,):
            return _STORE.mark_inbox_completed(conn, inbox_id, promote_to_tail=True)
        case None:
            return None
        case _:
            raise ValueError("Malformed Bridge inbox ack row")


def _parse_utc(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.utcoffset() is not None else None


def _non_negative_span(
    started_at: str | None, ended_at: str | None
) -> tuple[str | None, str | None]:
    start = _parse_utc(started_at)
    end = _parse_utc(ended_at)
    if start is not None and end is not None and end < start:
        return started_at, None
    return started_at, ended_at


def _preserve_item_timing(
    conn: Connection, item_id: str, write: TimelineItemWrite
) -> TimelineItemWrite:
    existing = _STORE.get_item(conn, item_id)
    if existing is None:
        started_at, ended_at = _non_negative_span(write.started_at, write.ended_at)
    else:
        started_at = existing.started_at or write.started_at
        ended_at = write.ended_at or existing.ended_at
        started_at, ended_at = _non_negative_span(started_at, ended_at)
    if started_at == write.started_at and ended_at == write.ended_at:
        return write
    return replace(write, started_at=started_at, ended_at=ended_at)


def _apply_bridge_event(
    conn: Connection, binding: BridgeBinding, event: BridgeEvent, *, prices: PriceBook
) -> TimelineItemV4 | None:
    key = (binding.binding_id, binding.generation)
    match event.payload:
        case BridgeArp(event=InputInContext(key=operation_id)):
            return _complete_inbox_in_context(conn, binding, operation_id)
        case BridgeArp():
            return None
        case BridgeProjection() as item:
            if item.item.kind not in {k.value for k in TimelineItemKind}:
                return None
            item_id = f"br:{binding.binding_id}:{item.provider_turn_id}:{item.provider_item_id}"
            handled, reconciled = _reconcile_projected_input(conn, binding, item, item_id)
            if handled:
                return reconciled
            status = (
                TimelineItemStatus.STREAMING
                if item.item.activity_pending
                else TimelineItemStatus.COMPLETED
            )
            write = timeline_item_write_from_item(
                item.item,
                item_id=item_id,
                turn_id=f"br:{binding.binding_id}:{item.provider_turn_id}",
                status=status,
                provider_turn_id=item.provider_turn_id,
                reply_mode=(
                    "bridge" if item.item.kind == TimelineItemKind.ASSISTANT_MESSAGE.value else None
                ),
            )
            return _STORE.upsert_item(conn, _preserve_item_timing(conn, item_id, write))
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
        case BridgeStatus() as bridge_status:
            projected = projected_status_from_bridge(bridge_status)
            _ = conn.execute(
                """
                INSERT INTO host_bridge_status (binding_id, generation, status)
                VALUES (?, ?, ?) ON CONFLICT(binding_id, generation)
                DO UPDATE SET status = excluded.status
                """,
                (*key, projected),
            )
            return None
        case BridgeUsage() as usage:
            row = price_usage_row(
                call_id=usage.call_id,
                turn_inbox_id=0,
                occurred_at=datetime.fromisoformat(usage.occurred_at),
                source=binding.provider,
                raw_model=usage.model,
                calls=1,
                tokens_in=usage.input_tokens,
                tokens_out=usage.output_tokens,
                tokens_reasoning=usage.reasoning_tokens,
                cache_read=usage.cache_read_tokens,
                cache_write_5m=usage.cache_write_5m,
                cache_write_1h=usage.cache_write_1h,
                cache_write_30m=usage.cache_write_30m,
                prices=prices,
                has_tokens=usage.has_tokens,
            )
            _ = upsert_usage_rows(conn, (row,))
            return None


def _insert_event(
    conn: Connection,
    binding: BridgeBinding,
    event: BridgeEvent,
    digest: bytes,
    *,
    prices: PriceBook,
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
    return _apply_bridge_event(conn, binding, event, prices=prices)


def _stored_event(conn: Connection, binding: BridgeBinding, seq: int) -> object:
    return object_of(
        conn.execute(
            "SELECT event_id, digest FROM host_bridge_event "
            "WHERE binding_id = ? AND generation = ? AND seq = ?",
            (binding.binding_id, binding.generation, seq),
        ).fetchone
    )


def _append(
    conn: Connection,
    binding: BridgeBinding,
    event: BridgeEvent,
    watermark: int,
    committed: int,
    *,
    prices: PriceBook,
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
        upserted = _insert_event(conn, binding, event, digest, prices=prices)
    except (IntegrityError, ValueError) as error:
        raise BridgeRequestError(
            409,
            "event_conflict",
            "Bridge event ID or projection position conflicts",
            watermark=committed,
        ) from error
    return event.seq, upserted


def append_events(
    conn: Connection,
    binding: BridgeBinding,
    events: list[BridgeEvent],
    *,
    prices: PriceBook | None = None,
) -> tuple[int, bool]:
    watermark, changed, _ = append_events_with_items(conn, binding, events, prices=prices)
    return watermark, changed


def append_events_with_items(
    conn: Connection,
    binding: BridgeBinding,
    events: list[BridgeEvent],
    *,
    prices: PriceBook | None = None,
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
    book = default_bridge_prices() if prices is None else prices
    upserted: list[TimelineItemV4] = []
    for event in events:
        watermark, item = _append(conn, binding, event, watermark, committed, prices=book)
        if item is not None:
            upserted.append(item)
    return watermark, watermark != committed, tuple(upserted)
