"""Write what the Bridge read of a session into the Agent's records.

The Bridge reads the CLI's own record and may send any part of it again: after a lost
response, and from the start after it restarts. Every payload here is keyed (timeline items by
item id, usage by call id, turns by provider turn id, status by binding), so a repeat changes
nothing.

The turn, the receipt of an input and the status decide what the Host does next, so an event whose
record cannot be written is refused and sent again. The timeline only shows the items: one that it
refuses is accepted, noted there as missing, and shown when the Bridge reads the record again.
"""

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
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
    BridgeItemRef,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.session import BackgroundItem, BackgroundKind
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    projected_harness,
    read_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.timeline_display import (
    NotShown,
    missing_place,
    note_missing,
    note_shown,
    show,
)
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError
from meiva_meta_harness.domain.timeline.mapping import timeline_item_write_from_item
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

from .turns import (
    observe_projection,
    observe_status,
    observe_turn_event,
    parse_utc,
    projected_turn_key,
)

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
        scheduled_at=entry.scheduled_at,
        working=entry.working,
        parent_id=entry.parent_id,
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


def turn_to_read_from(conn: Connection, binding: BridgeBinding) -> str | None:
    """The provider turn from which a restarted Bridge reads the record again: the first one that
    this session worked on here.

    An item that the timeline refused may have left no trace on it, so no later turn is safe to
    begin at. What is shown already does not change."""
    prefix = f"{projected_harness(binding.provider)}:{binding.native_session_id}"
    row = object_of(
        conn.execute(
            "SELECT json_extract(result_json, '$.provider_turn_id') FROM host_projected_turns "
            "WHERE turn_key >= ? AND turn_key < ? ORDER BY rowid LIMIT 1",
            (f"{prefix}:", f"{prefix};"),
        ).fetchone
    )
    match row:
        case None:
            current = read_open_turn(conn)
            ours = current is not None and current.session_id == binding.native_session_id
            return current.provider_turn_id if current is not None and ours else None
        case (str() as turn,):
            return turn
        case _:
            raise ValueError("Malformed projected turn result")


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


def _acknowledge_input(
    conn: Connection, binding: BridgeBinding, item: BridgeProjection
) -> int | None:
    """Record that the session took the message this item shows: the record proves it.

    Returns the Inbox id while the message's row is not joined to the item."""
    if item.item.kind != TimelineItemKind.USER_MESSAGE.value or item.input_key is None:
        return None
    matched = _unlinked_input(conn, binding, item.input_key)
    if matched is None:
        return None
    inbox_id, operation = matched
    _ = conn.execute(
        "INSERT INTO host_client_inbox_ack "
        "(inbox_id, binding_id, operation_id, provider, native_key) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT DO NOTHING",
        (inbox_id, binding.binding_id, operation, binding.provider, operation),
    )
    return inbox_id


def _join_input(
    conn: Connection,
    item: BridgeProjection,
    item_id: str,
    inbox_id: int | None,
    place: Callable[[], int | None],
) -> bool:
    """Complete the `inbox:<id>` row that a recorded user message came from.

    A record shows every input the Bridge delivered as user-role text, including the
    `<system_note>` envelope of a peer, schedule or platform note. Who sent it is known only to
    the Inbox row, so the record completes that row (keeping its kind, note type and source)
    instead of becoming a second, human-looking `user_message`. A row that still waited goes to the
    `place` of the item.

    Returns whether it was one of those; such an item adds no `br:...` row.
    """
    if item.item.kind != TimelineItemKind.USER_MESSAGE.value:
        return False
    if _STORE.get_item(conn, item_id) is not None:
        return False
    # Joined before; not every joined record row names an input id.
    if _STORE.get_item_by_source_key(conn, item_id) is not None:
        return True
    existing = None if inbox_id is None else _STORE.get_item_by_inbox_id(conn, inbox_id)
    if existing is None:
        return False
    meta = (
        existing.meta.model_copy(update={"provider_turn_id": item.provider_turn_id})
        if existing.meta.provider_turn_id is None
        else existing.meta
    )
    waited = existing.status is TimelineItemStatus.PENDING
    before = place() if waited else None
    successor = None if before is None else _STORE.get_item_by_seq(conn, before)
    _ = _STORE.upsert_item(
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
        promote_to_tail=waited,
    )
    if successor is not None:
        _STORE.move_before(conn, existing.item_id, successor.item_id)
    return True


def _non_negative_span(
    started_at: str | None, ended_at: str | None
) -> tuple[str | None, str | None]:
    start = parse_utc(started_at)
    end = parse_utc(ended_at)
    if start is not None and end is not None and end < start:
        return started_at, None
    return started_at, ended_at


def _later_turns(conn: Connection, turn_key: str) -> tuple[str, ...]:
    """The provider turns that came after this one. The order in which the Host recorded them
    decides when their start times do not."""
    rows = conn.execute(
        """
        WITH own AS (SELECT started_at, rowid AS place FROM host_projected_turns WHERE turn_key = ?)
        SELECT json_extract(t.result_json, '$.provider_turn_id')
        FROM host_projected_turns AS t, own
        WHERE CASE WHEN t.started_at <> own.started_at
            THEN t.started_at > own.started_at ELSE t.rowid > own.place END
        UNION ALL SELECT provider_turn_id FROM host_open_turn WHERE EXISTS (SELECT 1 FROM own)
        """,
        (turn_key,),
    )
    turns: list[str] = []
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as turn,):
                turns.append(turn)
            case _:
                raise ValueError("Malformed projected turn")
    return tuple(turns)


def _seq_of(conn: Connection, item_id: str) -> int | None:
    """Where a record item ends: at its own row or the input row it was joined to, or at the note
    that a part of it is missing."""
    row = _STORE.get_item(conn, item_id) or _STORE.get_item_by_source_key(conn, item_id)
    places = (None if row is None else int(row.seq), missing_place(conn, item_id))
    return max((seq for seq in places if seq is not None), default=None)


def _place_in_record(
    conn: Connection, binding: BridgeBinding, item: BridgeProjection, item_id: str
) -> int | None:
    """The row that a new row for this item goes directly before; None for the end.

    It is the first row that follows in the record: the first of this turn, or of a later one, that
    stands after the item before this one. The note about a missing item counts as its row, and the
    item takes the place of its own note. When nothing shows where the item before this one
    belongs, the turn ends with this one."""
    if (noted := missing_place(conn, item_id)) is not None:
        return noted
    turns = _later_turns(conn, projected_turn_key(binding, item.provider_turn_id))
    after = _seq_of(conn, item_id)
    if after is None:
        after = 0 if item.follows is None else _seq_of(conn, _record_item_id(binding, item.follows))
    if after is not None:
        turns = (item.provider_turn_id, *turns)
    if not turns:
        return None
    row = object_of(
        conn.execute(
            "SELECT seq FROM timeline_items WHERE seq > ? AND json_extract(meta_json, "
            "'$.provider_turn_id') IN (SELECT value FROM json_each(?)) ORDER BY seq LIMIT 1",
            (after or 0, json.dumps(turns)),
        ).fetchone
    )
    match row:
        case None:
            return None
        case (int() as seq,):
            return seq
        case _:
            raise ValueError("Malformed timeline place")


def _write_item(
    conn: Connection, write: TimelineItemWrite, place: Callable[[], int | None]
) -> TimelineItemV4:
    """Upsert a record item, a new one at its `place`. An older copy never undoes a newer one."""
    existing = _STORE.get_item(conn, write.item_id)
    if existing is None:
        started_at, ended_at = _non_negative_span(write.started_at, write.ended_at)
        before = place()
        return _STORE.upsert_item(
            conn,
            replace(write, started_at=started_at, ended_at=ended_at),
            before_seq=None if before is None else _STORE.make_room(conn, before, 1),
        )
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


def _record_item_id(binding: BridgeBinding, item: BridgeProjection | BridgeItemRef) -> str:
    """Claude and Antigravity item ids are places in the record, so they name the item alone:
    the turn can differ between two readings. A Codex item id is unique within its turn."""
    if binding.provider == "codex":
        return f"br:{binding.binding_id}:{item.provider_turn_id}:{item.provider_item_id}"
    return f"br:{binding.binding_id}:{item.provider_item_id}"


def _apply_projection(conn: Connection, binding: BridgeBinding, item: BridgeProjection) -> None:
    observe_projection(conn, binding, item)
    inbox_id = _acknowledge_input(conn, binding, item)
    if item.item.kind not in {k.value for k in TimelineItemKind}:
        return
    item_id = _record_item_id(binding, item)

    def place() -> int | None:
        return _place_in_record(conn, binding, item, item_id)

    shown = show(
        conn,
        f"Bridge {_payload_identity(item)} of binding {binding.binding_id}",
        lambda: _write_row(conn, binding, item, item_id, inbox_id, place),
    )
    if isinstance(shown, NotShown):
        note_missing(
            conn,
            item_id,
            "Part of this turn is not shown yet. It is saved and will appear after the Bridge "
            "restarts.",
            provider_turn_id=item.provider_turn_id,
            created_at=item.item.created_at,
            place=place,
        )
    else:
        note_shown(conn, item_id)


def _write_row(
    conn: Connection,
    binding: BridgeBinding,
    item: BridgeProjection,
    item_id: str,
    inbox_id: int | None,
    place: Callable[[], int | None],
) -> None:
    if _join_input(conn, item, item_id, inbox_id, place):
        return
    status = (
        TimelineItemStatus.STREAMING if item.item.activity_pending else TimelineItemStatus.COMPLETED
    )
    _ = _write_item(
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
        place,
    )


def _apply(conn: Connection, binding: BridgeBinding, payload: BridgePayload) -> None:
    match payload:
        case BridgeArp(event=arp):
            observe_turn_event(conn, binding, arp)
        case BridgeProjection() as item:
            _apply_projection(conn, binding, item)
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


def _payload_identity(payload: BridgePayload) -> str:
    """The payload's kind and ids, never its content."""
    match payload:
        case BridgeProjection():
            return (
                f"item kind={payload.item.kind} turn={payload.provider_turn_id} "
                f"item={payload.provider_item_id}"
            )
        case BridgeArp():
            return f"turn event={type(payload.event).__name__}"
        case BridgeStatus():
            return f"status={payload.status}"


def apply_events(
    conn: Connection,
    binding: BridgeBinding,
    payloads: Sequence[BridgePayload],
) -> None:
    """Apply one batch in the caller's transaction."""
    for payload in payloads:
        try:
            _apply(conn, binding, payload)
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
