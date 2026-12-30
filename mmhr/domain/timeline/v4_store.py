"""Pure SQLite storage access for Timeline v4 (`timeline_meta` and `timeline_items`).

Callers own the `sqlite3.Connection` and its transaction boundaries; write methods require
`conn.in_transaction` and bump `timeline_meta.rev` atomically inside the caller's transaction.
Reads scan only `timeline_meta` and `timeline_items` with zero joins.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass, field, replace

from base.api_contracts.conversation.timeline.timeline_v4 import (
    DEFAULT_TIMELINE_PAGE_LIMIT,
    MAX_REPLAY_CHANGES,
    MAX_TIMELINE_PAGE_BYTES,
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
    can_transition_status,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.host.boundary.untyped import object_of, object_sequence
from mmhr.domain.timeline.user_view import show_if_unread
from mmhr.domain.timeline.v4_codec import (
    SELECT_COLUMNS,
    is_for_user,
    row_to_item,
)
from mmhr.domain.timeline.v4_queries import (
    TimelineChangesResult as TimelineChangesResult,
)
from mmhr.domain.timeline.v4_queries import (
    TimelinePageResult as TimelinePageResult,
)
from mmhr.domain.timeline.v4_queries import (
    head_cursor,
    latest_assistant_message,
    latest_assistant_message_seq,
    latest_item_seq,
    read_changes_since,
    read_item_where,
    read_page,
    read_record_item,
    recent_conversation,
)


class InvalidStatusTransitionError(ValueError):
    """Raised when an upsert attempts a forbidden terminal status regression."""


class ItemConflictError(ValueError):
    """Raised when an upsert tries to mutate immutable identity columns of an existing item."""


@dataclass(frozen=True, slots=True)
class TimelineItemWrite:
    """Validated input payload for inserting or upserting one `timeline_items` row."""

    item_id: str
    kind: TimelineItemKind
    status: TimelineItemStatus
    payload: str
    turn_id: str | None = None
    parent_item_id: str | None = None
    note_type: str | None = None
    note_harness: Harness | None = None
    source: str | None = None
    show_timestamp: bool = True
    body_state: TimelineBodyState = TimelineBodyState.AVAILABLE
    created_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    inbox_id: int | None = None
    source_key: str | None = None
    meta: TimelineItemMeta = field(default_factory=TimelineItemMeta)


def _require_write_transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("TimelineStoreV4 writes require an active transaction")


def _next_seq(conn: sqlite3.Connection) -> int:
    row = object_of(
        conn.execute(
            "UPDATE sqlite_sequence "
            "SET seq = MAX(seq, COALESCE((SELECT MAX(seq) FROM timeline_items), 0)) + 1 "
            "WHERE name = 'timeline_items' "
            "RETURNING seq"
        ).fetchone
    )
    match row:
        case (int() as seq,) if seq > 0:
            return seq
        case _:
            raise RuntimeError("Invalid sqlite_sequence row for timeline_items")


def _free_seq_before(conn: sqlite3.Connection, before_seq: int) -> int:
    row = object_of(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM timeline_items WHERE seq < ?", (before_seq,)
        ).fetchone
    )
    match row:
        case (int() as seq,) if seq < before_seq:
            return seq
        case _:
            raise ValueError("No free place was made before this timeline row")


def _next_rev(conn: sqlite3.Connection) -> int:
    row = object_of(
        conn.execute(
            "INSERT INTO timeline_meta (singleton, rev) VALUES (1, 1) "
            "ON CONFLICT(singleton) DO UPDATE SET rev = timeline_meta.rev + 1 "
            "RETURNING rev"
        ).fetchone
    )
    match row:
        case (int() as rev,) if rev > 0:
            return rev
        case _:
            raise RuntimeError("Invalid timeline_meta.rev row")


def timeline_wire_item(item: TimelineItemWrite, *, seq: str, rev: str) -> TimelineItemV4:
    return TimelineItemV4(
        seq=seq,
        rev=rev,
        item_id=item.item_id,
        turn_id=item.turn_id,
        parent_item_id=item.parent_item_id,
        kind=item.kind,
        status=item.status,
        note_type=item.note_type,
        note_harness=item.note_harness,
        source=item.source,
        show_timestamp=item.show_timestamp,
        payload=item.payload,
        body_state=item.body_state,
        created_at=item.created_at,
        started_at=item.started_at,
        ended_at=item.ended_at,
        inbox_id=item.inbox_id,
        meta=item.meta,
    )


def _validate_write(item: TimelineItemWrite) -> str:
    _ = timeline_wire_item(item, seq="1", rev="1")
    if item.source_key is not None and item.source_key == "":
        raise ValueError("source_key must be non-empty when set")
    return item.meta.model_dump_json()


def _item_matches_write(
    existing: TimelineItemV4, existing_source_key: str | None, item: TimelineItemWrite
) -> bool:
    return (
        existing.turn_id,
        existing.parent_item_id,
        existing.kind,
        existing.status,
        existing.note_type,
        existing.note_harness,
        existing.source,
        existing.show_timestamp,
        existing.payload,
        existing.body_state,
        existing.created_at,
        existing.started_at,
        existing.ended_at,
        existing.inbox_id,
        existing_source_key,
        existing.meta,
    ) == (
        item.turn_id,
        item.parent_item_id,
        item.kind,
        item.status,
        item.note_type,
        item.note_harness,
        item.source,
        item.show_timestamp,
        item.payload,
        item.body_state,
        item.created_at,
        item.started_at,
        item.ended_at,
        item.inbox_id,
        item.source_key,
        item.meta,
    )


def _show_new_message(conn: sqlite3.Connection, item: TimelineItemV4) -> TimelineItemV4:
    """Show the Agent to the user when the written row is a message they have not read."""
    if item.kind is TimelineItemKind.ASSISTANT_MESSAGE and is_for_user(item):
        show_if_unread(conn, int(item.seq))
    return item


class TimelineStoreV4:
    """Stateless repository over the Timeline v4 tables on a caller-supplied connection."""

    def head_cursor(self, conn: sqlite3.Connection) -> tuple[int, int]:
        return head_cursor(conn)

    def get_item(self, conn: sqlite3.Connection, item_id: str) -> TimelineItemV4 | None:
        return read_item_where(
            conn,
            f"SELECT {SELECT_COLUMNS} FROM timeline_items WHERE item_id = ?",  # noqa: S608
            item_id,
        )

    def get_record_item(self, conn: sqlite3.Connection, item_id: str) -> TimelineItemV4 | None:
        return read_record_item(conn, item_id)

    def make_room(self, conn: sqlite3.Connection, before_seq: int, places: int) -> int:
        """Leave `places` free places before the row at `before_seq`, and return its new place.

        The rows from it on move down, and what the user has seen moves with them, so a row
        written there does not count as new."""
        _require_write_transaction(conn)
        base = _next_rev(conn) - before_seq
        _ = conn.execute("UPDATE timeline_items SET seq = -seq WHERE seq >= ?", (before_seq,))
        _ = conn.execute(
            "UPDATE timeline_items SET seq = ? - seq, rev = ? - seq WHERE seq < 0", (places, base)
        )
        _ = conn.execute(
            "UPDATE timeline_meta SET rev = MAX(rev, (SELECT MAX(rev) FROM timeline_items))"
        )
        _ = conn.execute(
            "UPDATE publication_read_state SET seen_seq = seen_seq + ? WHERE seen_seq >= ?",
            (places, before_seq),
        )
        return before_seq + places

    def append_item(
        self,
        conn: sqlite3.Connection,
        item: TimelineItemWrite,
        *,
        before_seq: int | None = None,
    ) -> TimelineItemV4:
        """Add a row at the end, or at the last free place before the row at `before_seq`."""
        _require_write_transaction(conn)
        meta_json = _validate_write(item)
        place = None if before_seq is None else _free_seq_before(conn, before_seq)
        rev = _next_rev(conn)
        row = object_of(
            conn.execute(
                """
                INSERT INTO timeline_items (
                    seq, rev, item_id, turn_id, parent_item_id, kind, status,
                    note_type, note_harness, source, show_timestamp,
                    payload, body_state, created_at, started_at, ended_at,
                    inbox_id, source_key, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING seq
                """,
                (
                    place,
                    rev,
                    item.item_id,
                    item.turn_id,
                    item.parent_item_id,
                    item.kind.value,
                    item.status.value,
                    item.note_type,
                    None if item.note_harness is None else item.note_harness.value,
                    item.source,
                    int(item.show_timestamp),
                    item.payload,
                    item.body_state.value,
                    item.created_at,
                    item.started_at,
                    item.ended_at,
                    item.inbox_id,
                    item.source_key,
                    meta_json,
                ),
            ).fetchone
        )
        match row:
            case (int() as seq,) if seq > 0:
                written = TimelineItemV4(
                    seq=str(seq),
                    rev=str(rev),
                    item_id=item.item_id,
                    turn_id=item.turn_id,
                    parent_item_id=item.parent_item_id,
                    kind=item.kind,
                    status=item.status,
                    note_type=item.note_type,
                    note_harness=item.note_harness,
                    source=item.source,
                    show_timestamp=item.show_timestamp,
                    payload=item.payload,
                    body_state=item.body_state,
                    created_at=item.created_at,
                    started_at=item.started_at,
                    ended_at=item.ended_at,
                    inbox_id=item.inbox_id,
                    meta=item.meta,
                )
                return _show_new_message(conn, written)
            case _:
                raise RuntimeError("Malformed RETURNING seq from timeline_items insert")

    def _latest_admitted_seq(self, conn: sqlite3.Connection) -> int:
        row = object_of(
            conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM timeline_items WHERE status <> ?",
                (TimelineItemStatus.PENDING.value,),
            ).fetchone
        )
        match row:
            case (int() as seq,) if seq >= 0:
                return seq
            case _:
                raise RuntimeError("Malformed timeline_items admitted seq")

    def _resolve_target_seq(
        self, conn: sqlite3.Connection, existing_seq: int, *, promote_to_tail: bool
    ) -> int:
        if not promote_to_tail:
            return existing_seq
        return _next_seq(conn) if existing_seq < self._latest_admitted_seq(conn) else existing_seq

    def upsert_item(
        self,
        conn: sqlite3.Connection,
        item: TimelineItemWrite,
        *,
        promote_to_tail: bool = False,
        before_seq: int | None = None,
    ) -> TimelineItemV4:
        """Write a row in its place; `before_seq` is only for a row that has none yet.

        A reply keeps the `started_at` it has: only its live row saw the first text appear."""
        _require_write_transaction(conn)
        meta_json = _validate_write(item)
        raw = object_of(
            conn.execute(
                f"SELECT {SELECT_COLUMNS} FROM timeline_items WHERE item_id = ?",  # noqa: S608
                (item.item_id,),
            ).fetchone
        )
        if raw is None:
            return self.append_item(conn, item, before_seq=before_seq)

        existing, existing_source_key = row_to_item(raw)
        if existing.kind is not item.kind:
            raise ItemConflictError(
                f"Cannot change kind of {item.item_id!r} from {existing.kind.value} "
                f"to {item.kind.value}"
            )
        if existing.inbox_id != item.inbox_id:
            raise ItemConflictError(f"Cannot change inbox_id of {item.item_id!r}")
        if existing_source_key is not None and existing_source_key != item.source_key:
            raise ItemConflictError(f"Cannot change source_key of {item.item_id!r}")
        if not can_transition_status(existing.status, item.status):
            raise InvalidStatusTransitionError(
                f"Forbidden transition for {item.item_id!r}: "
                f"{existing.status.value} -> {item.status.value}"
            )
        if existing.kind is TimelineItemKind.ASSISTANT_MESSAGE and existing.started_at is not None:
            item = replace(item, started_at=existing.started_at)
        existing_seq = int(existing.seq)
        target_seq = self._resolve_target_seq(conn, existing_seq, promote_to_tail=promote_to_tail)
        if target_seq == existing_seq and _item_matches_write(existing, existing_source_key, item):
            return existing

        rev = _next_rev(conn)
        _ = conn.execute(
            """
            UPDATE timeline_items
            SET seq = ?, rev = ?, turn_id = ?, parent_item_id = ?, status = ?,
                note_type = ?, note_harness = ?, source = ?,
                show_timestamp = ?, payload = ?, body_state = ?, created_at = ?,
                started_at = ?, ended_at = ?, meta_json = ?,
                source_key = COALESCE(source_key, ?)
            WHERE item_id = ?
            """,
            (
                target_seq,
                rev,
                item.turn_id,
                item.parent_item_id,
                item.status.value,
                item.note_type,
                None if item.note_harness is None else item.note_harness.value,
                item.source,
                int(item.show_timestamp),
                item.payload,
                item.body_state.value,
                item.created_at,
                item.started_at,
                item.ended_at,
                meta_json,
                item.source_key,
                item.item_id,
            ),
        )
        written = existing.model_copy(
            update={
                "seq": str(target_seq),
                "rev": str(rev),
                "turn_id": item.turn_id,
                "parent_item_id": item.parent_item_id,
                "status": item.status,
                "note_type": item.note_type,
                "note_harness": item.note_harness,
                "source": item.source,
                "show_timestamp": item.show_timestamp,
                "payload": item.payload,
                "body_state": item.body_state,
                "created_at": item.created_at,
                "started_at": item.started_at,
                "ended_at": item.ended_at,
                "meta": item.meta,
            }
        )
        return _show_new_message(conn, written)

    def move_before(self, conn: sqlite3.Connection, item_id: str, successor_id: str) -> None:
        """Put a row that stands after `successor_id` directly before it.

        The rows in between move down by one place, and what the user has seen moves with them."""
        _require_write_transaction(conn)
        moved, successor = self.get_item(conn, item_id), self.get_item(conn, successor_id)
        if moved is None or successor is None:
            raise ValueError("Only stored timeline rows can be put in order")
        source, target = int(moved.seq), int(successor.seq)
        if source < target:
            return

        def place(old: int, new: int) -> None:
            _ = conn.execute(
                "UPDATE timeline_items SET seq = ?, rev = ? WHERE seq = ?",
                (new, _next_rev(conn), old),
            )

        place(source, -source)
        between = object_sequence(
            conn.execute(
                "SELECT seq FROM timeline_items WHERE seq >= ? AND seq < ? ORDER BY seq DESC",
                (target, source),
            ).fetchall()
        )
        for row in between:
            match row:
                case (int() as seq,):
                    place(seq, seq + 1)
                case _:
                    raise RuntimeError("Invalid timeline_items.seq row")
        place(-source, target)
        _ = conn.execute(
            "UPDATE publication_read_state SET seen_seq = seen_seq + 1 "
            "WHERE seen_seq >= ? AND seen_seq < ?",
            (target, source),
        )

    def read_page(
        self,
        conn: sqlite3.Connection,
        *,
        before_seq: int | None = None,
        after_seq: int | None = None,
        limit: int = DEFAULT_TIMELINE_PAGE_LIMIT,
        max_bytes: int = MAX_TIMELINE_PAGE_BYTES,
    ) -> TimelinePageResult:
        return read_page(
            conn, before_seq=before_seq, after_seq=after_seq, limit=limit, max_bytes=max_bytes
        )

    def read_changes_since(
        self,
        conn: sqlite3.Connection,
        after_rev: int,
        *,
        max_rows: int = MAX_REPLAY_CHANGES,
    ) -> TimelineChangesResult:
        return read_changes_since(
            conn, after_rev, max_rows=max_rows, max_replay_changes=MAX_REPLAY_CHANGES
        )

    def latest_assistant_message(
        self,
        conn: sqlite3.Connection,
        *,
        user_facing_only: bool = True,
    ) -> TimelineItemV4 | None:
        return latest_assistant_message(conn, user_facing_only=user_facing_only)

    def recent_conversation(
        self, conn: sqlite3.Connection, *, limit: int, exclude_inbox: Collection[int] = ()
    ) -> list[TimelineItemV4]:
        return recent_conversation(conn, limit=limit, exclude_inbox=exclude_inbox)

    def get_item_by_inbox_id(
        self, conn: sqlite3.Connection, inbox_id: int
    ) -> TimelineItemV4 | None:
        return read_item_where(
            conn,
            f"SELECT {SELECT_COLUMNS} FROM timeline_items WHERE inbox_id = ?",  # noqa: S608
            inbox_id,
        )

    def get_item_by_seq(self, conn: sqlite3.Connection, seq: int) -> TimelineItemV4 | None:
        return read_item_where(
            conn,
            f"SELECT {SELECT_COLUMNS} FROM timeline_items WHERE seq = ?",  # noqa: S608
            seq,
        )

    def get_item_by_source_key(
        self, conn: sqlite3.Connection, source_key: str
    ) -> TimelineItemV4 | None:
        return read_item_where(
            conn,
            f"SELECT {SELECT_COLUMNS} FROM timeline_items WHERE source_key = ?",  # noqa: S608
            source_key,
        )

    def latest_assistant_message_seq(
        self, conn: sqlite3.Connection, *, user_facing_only: bool = True
    ) -> int:
        return latest_assistant_message_seq(conn, user_facing_only=user_facing_only)

    def latest_item_seq(self, conn: sqlite3.Connection) -> int:
        return latest_item_seq(conn)

    def mark_inbox_completed(
        self,
        conn: sqlite3.Connection,
        inbox_id: int,
        *,
        ended_at: str | None = None,
        promote_to_tail: bool = False,
    ) -> TimelineItemV4 | None:
        """Transition a pending inbox item to completed monotonically inside a write tx."""
        _require_write_transaction(conn)
        raw = object_of(
            conn.execute(
                f"SELECT {SELECT_COLUMNS} FROM timeline_items WHERE inbox_id = ?",  # noqa: S608
                (inbox_id,),
            ).fetchone
        )
        if raw is None:
            return None
        existing, _ = row_to_item(raw)
        if existing.status is not TimelineItemStatus.PENDING:
            return None
        target_seq = self._resolve_target_seq(
            conn, int(existing.seq), promote_to_tail=promote_to_tail
        )
        rev = _next_rev(conn)
        new_ended = existing.ended_at if existing.ended_at is not None else ended_at
        _ = conn.execute(
            "UPDATE timeline_items SET seq = ?, rev = ?, status = ?, ended_at = ? "
            "WHERE item_id = ? AND status = ?",
            (
                target_seq,
                rev,
                TimelineItemStatus.COMPLETED.value,
                new_ended,
                existing.item_id,
                TimelineItemStatus.PENDING.value,
            ),
        )
        return existing.model_copy(
            update={
                "seq": str(target_seq),
                "rev": str(rev),
                "status": TimelineItemStatus.COMPLETED,
                "ended_at": new_ended,
            }
        )

    def interrupt_streaming(
        self, conn: sqlite3.Connection, *, running_turn: str | None
    ) -> tuple[TimelineItemV4, ...]:
        """Close every open item that is not part of `running_turn`.

        Its end was never seen, so `ended_at` stays as it is."""
        _require_write_transaction(conn)
        # The first condition is the one of `idx_timeline_items_active`.
        rows = object_sequence(
            conn.execute(
                f"SELECT {SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
                "WHERE status IN ('pending', 'streaming') AND status = 'streaming' "
                "AND turn_id IS NOT ? ORDER BY seq",
                (running_turn,),
            ).fetchall()
        )
        closed: list[TimelineItemV4] = []
        for row in rows:
            item, _ = row_to_item(row)
            rev = _next_rev(conn)
            status = TimelineItemStatus.INTERRUPTED
            _ = conn.execute(
                "UPDATE timeline_items SET rev = ?, status = ? WHERE item_id = ?",
                (rev, status.value, item.item_id),
            )
            closed.append(item.model_copy(update={"rev": str(rev), "status": status}))
        return tuple(closed)
