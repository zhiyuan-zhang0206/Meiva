"""Write what the Bridge read of a session into the Agent's records.

The Bridge reads the CLI's own record and may send any part of it again: after a lost
response, and from the start after it restarts. Every payload here is keyed (timeline items by
item id, usage by call id, turns by provider turn id, status by binding), so a repeat changes
nothing.
"""

import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from sqlite3 import Connection, IntegrityError

from pydantic import TypeAdapter

from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBackgroundItem,
    BridgeBinding,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
    BridgeUsage,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.session import BackgroundItem, BackgroundKind
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_price_book
from meiva_meta_harness.agent_host.invocation.provider.usage_record import price_usage_row
from meiva_meta_harness.agent_host.invocation.settlement.usage_rows import upsert_usage_rows
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError
from meiva_meta_harness.domain.timeline.mapping import timeline_item_write_from_item
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

from .turns import observe_projection, observe_status, observe_turn_event, parse_utc

_log = logging.getLogger(__name__)
_STORE = TimelineStoreV4()
_BACKGROUND: TypeAdapter[list[BridgeBackgroundItem]] = TypeAdapter(list[BridgeBackgroundItem])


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


def read_bridge_background(conn: Connection, binding_id: str) -> tuple[BackgroundItem, ...]:
    """The background work the Bridge last reported with this binding's status."""
    row = object_of(
        conn.execute(
            "SELECT background_json FROM host_bridge_status WHERE binding_id = ?", (binding_id,)
        ).fetchone
    )
    match row:
        case None:
            return ()
        case (str() as raw,):
            return tuple(_to_background_item(entry) for entry in _BACKGROUND.validate_json(raw))
        case _:
            raise ValueError("Malformed Bridge background row")


def latest_applied_model(
    payloads: Sequence[BridgePayload],
) -> tuple[str | None, str | None] | None:
    """Return the latest `(model, reasoning_effort)` that the batch reports, if any."""
    updated: tuple[str | None, str | None] | None = None
    for status in payloads:
        if not isinstance(status, BridgeStatus):
            continue
        if status.model is not None:
            updated = (status.model, status.reasoning_effort)
        elif status.reasoning_effort is not None:
            prev_model = updated[0] if updated is not None else None
            updated = (prev_model, status.reasoning_effort)
    return updated


def last_recorded_turn(conn: Connection, binding_id: str) -> str | None:
    """The provider turn of the newest timeline item that this binding's session added."""
    row = object_of(
        conn.execute(
            # `+item_id` makes SQLite walk back from the newest row instead of sorting them all.
            "SELECT json_extract(meta_json, '$.provider_turn_id') FROM timeline_items "
            "WHERE +item_id >= ? AND +item_id < ? ORDER BY seq DESC LIMIT 1",
            (f"br:{binding_id}:", f"br:{binding_id};"),
        ).fetchone
    )
    match row:
        case None | (None,):
            return None
        case (str() as turn,):
            return turn
        case _:
            raise ValueError("Malformed Bridge timeline turn")


def read_projected_status(conn: Connection, binding_id: str) -> AttachedRunStatus:
    row = object_of(
        conn.execute(
            "SELECT status FROM host_bridge_status WHERE binding_id = ?", (binding_id,)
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


def _unlinked_input(
    conn: Connection, binding: BridgeBinding, input_key: str
) -> tuple[int, str] | None:
    """The Inbox row whose message the record names `input_key`, not yet joined to a record item.

    The Bridge sends a message under its operation id. Claude Code records the uuid derived from
    it, the other CLIs the id itself.
    """
    rows = conn.execute(
        "SELECT i.id, i.inbox_operation_id FROM timeline_items AS t "
        "JOIN host_inbox AS i ON i.id = t.inbox_id WHERE t.source_key IS NULL ORDER BY i.id"
    )
    for row in object_sequence(rows.fetchall()):
        match row:
            case (int() as inbox_id, str() as operation):
                recorded = key_uuid(operation) if binding.provider == "claude_code" else operation
                if recorded == input_key:
                    return inbox_id, operation
            case _:
                raise ValueError("Malformed Bridge input row")
    return None


def _join_input(
    conn: Connection, binding: BridgeBinding, item: BridgeProjection, item_id: str
) -> tuple[bool, TimelineItemV4 | None]:
    """Complete the `inbox:<id>` row that a recorded user message came from.

    A record shows every input the Bridge delivered as user-role text, including the
    `<system_note>` envelope of a peer, schedule or platform note. Who sent it is known only to
    the Inbox row, so the record completes that row (keeping its kind, note type and source)
    instead of becoming a second, human-looking `user_message`. The record also proves that the
    session took the message, so this is its receipt.

    Returns `(handled, updated_item)`; a handled item adds no `br:...` row.
    """
    if item.item.kind != TimelineItemKind.USER_MESSAGE.value:
        return False, None
    if _STORE.get_item(conn, item_id) is not None:
        return False, None
    # Joined before; not every joined record row names an input id.
    if _STORE.get_item_by_source_key(conn, item_id) is not None:
        return True, None
    if item.input_key is None:
        return False, None
    matched = _unlinked_input(conn, binding, item.input_key)
    if matched is None:
        return False, None
    inbox_id, operation = matched
    existing = _STORE.get_item_by_inbox_id(conn, inbox_id)
    if existing is None:
        return False, None
    _ = conn.execute(
        "INSERT INTO host_client_inbox_ack "
        "(inbox_id, binding_id, operation_id, provider, native_key) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT DO NOTHING",
        (inbox_id, binding.binding_id, operation, binding.provider, operation),
    )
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


def _non_negative_span(
    started_at: str | None, ended_at: str | None
) -> tuple[str | None, str | None]:
    start = parse_utc(started_at)
    end = parse_utc(ended_at)
    if start is not None and end is not None and end < start:
        return started_at, None
    return started_at, ended_at


def _write_item(conn: Connection, write: TimelineItemWrite) -> TimelineItemV4:
    """Upsert a record item. An older copy of it never undoes a newer one."""
    existing = _STORE.get_item(conn, write.item_id)
    if existing is None:
        started_at, ended_at = _non_negative_span(write.started_at, write.ended_at)
        return _STORE.upsert_item(conn, replace(write, started_at=started_at, ended_at=ended_at))
    if (
        existing.status is TimelineItemStatus.COMPLETED
        and write.status is TimelineItemStatus.STREAMING
    ):
        return existing
    started_at, ended_at = _non_negative_span(
        existing.started_at or write.started_at, write.ended_at or existing.ended_at
    )
    return _STORE.upsert_item(
        conn,
        replace(
            write,
            created_at=write.created_at or existing.created_at,
            started_at=started_at,
            ended_at=ended_at,
        ),
    )


def _record_item_id(binding: BridgeBinding, item: BridgeProjection) -> str:
    """Claude and Antigravity item ids are places in the record, so they name the item alone:
    the turn can differ between two readings. A Codex item id is unique within its turn."""
    if binding.provider == "codex":
        return f"br:{binding.binding_id}:{item.provider_turn_id}:{item.provider_item_id}"
    return f"br:{binding.binding_id}:{item.provider_item_id}"


def _apply_projection(
    conn: Connection, binding: BridgeBinding, item: BridgeProjection
) -> TimelineItemV4 | None:
    observe_projection(conn, binding, item)
    if item.item.kind not in {k.value for k in TimelineItemKind}:
        return None
    item_id = _record_item_id(binding, item)
    handled, joined = _join_input(conn, binding, item, item_id)
    if handled:
        return joined
    status = (
        TimelineItemStatus.STREAMING if item.item.activity_pending else TimelineItemStatus.COMPLETED
    )
    return _write_item(
        conn,
        timeline_item_write_from_item(
            item.item,
            item_id=item_id,
            turn_id=f"br:{binding.binding_id}:{item.provider_turn_id}",
            status=status,
            provider_turn_id=item.provider_turn_id,
            reply_mode=(
                "bridge" if item.item.kind == TimelineItemKind.ASSISTANT_MESSAGE.value else None
            ),
        ),
    )


def _apply(
    conn: Connection, binding: BridgeBinding, payload: BridgePayload, *, prices: PriceBook
) -> TimelineItemV4 | None:
    match payload:
        case BridgeArp(event=arp):
            observe_turn_event(conn, binding, arp)
            return None
        case BridgeProjection() as item:
            return _apply_projection(conn, binding, item)
        case BridgeStatus() as bridge_status:
            projected = projected_status_from_bridge(bridge_status)
            background = (
                [] if projected == "unavailable" else (bridge_status.background_items or [])
            )
            _ = conn.execute(
                """
                INSERT INTO host_bridge_status (binding_id, status, background_json)
                VALUES (?, ?, ?) ON CONFLICT(binding_id)
                DO UPDATE SET status = excluded.status, background_json = excluded.background_json
                """,
                (binding.binding_id, projected, _BACKGROUND.dump_json(list(background)).decode()),
            )
            observe_status(conn, projected)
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


def _payload_identity(payload: BridgePayload) -> str:
    """The payload's kind and ids, never its content."""
    match payload:
        case BridgeProjection():
            return (
                f"item kind={payload.item.kind} turn={payload.provider_turn_id} "
                f"item={payload.provider_item_id}"
            )
        case BridgeUsage():
            return f"usage call={payload.call_id}"
        case BridgeArp():
            return f"turn event={type(payload.event).__name__}"
        case BridgeStatus():
            return f"status={payload.status}"


def apply_events(
    conn: Connection,
    binding: BridgeBinding,
    payloads: Sequence[BridgePayload],
    *,
    prices: PriceBook | None = None,
) -> tuple[TimelineItemV4, ...]:
    """Apply one batch in the caller's transaction and return the timeline items it wrote."""
    book = load_price_book() if prices is None else prices
    upserted: list[TimelineItemV4] = []
    for payload in payloads:
        try:
            item = _apply(conn, binding, payload, prices=book)
        except (IntegrityError, ValueError) as error:
            # The Bridge resends from here until it is accepted. An error text may quote content.
            _log.warning(
                "Rejected Bridge payload: agent=%s binding=%s session=%s %s (%s)",
                binding.agent_uuid,
                binding.binding_id,
                binding.native_session_id,
                _payload_identity(payload),
                type(error).__name__,
            )
            raise BridgeRequestError(
                409, "event_rejected", "Bridge event cannot be applied"
            ) from error
        if item is not None:
            upserted.append(item)
    return tuple(upserted)
