"""Pure SQLite storage access for Timeline v4 (`timeline_meta` and `timeline_items`).

Callers own the `sqlite3.Connection` and its transaction boundaries; write methods require
`conn.in_transaction` and bump `timeline_meta.rev` atomically inside the caller's transaction.
Reads scan only `timeline_meta` and `timeline_items` with zero joins.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field, replace
from typing import Literal, TypeGuard

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    DEFAULT_TIMELINE_PAGE_LIMIT,
    MAX_REPLAY_CHANGES,
    MAX_TIMELINE_PAGE_BYTES,
    MAX_TIMELINE_PAGE_LIMIT,
    RunStateFrame,
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
    TimelinePageV4,
    can_transition_status,
)
from base.host.boundary.untyped import object_of, object_sequence
from base.log import logger
from meiva_meta_harness.domain.timeline.user_view import show_if_unread
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_visibility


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


@dataclass(frozen=True, slots=True)
class TimelinePageResult:
    """Internal cursor-sliced page result returned by `TimelineStoreV4.read_page`."""

    head_seq: int
    head_rev: int
    items: tuple[TimelineItemV4, ...]
    next_before_seq: int | None
    next_after_seq: int | None

    def to_wire(
        self,
        *,
        run: RunStateFrame,
        server_now: str,
    ) -> TimelinePageV4:
        return TimelinePageV4(
            head_seq=str(self.head_seq),
            head_rev=str(self.head_rev),
            items=self.items,
            next_before_seq=None if self.next_before_seq is None else str(self.next_before_seq),
            next_after_seq=None if self.next_after_seq is None else str(self.next_after_seq),
            active_turn_id=run.active_turn_id,
            run_status=run.run_status,
            turn_started_at=run.turn_started_at,
            server_now=server_now,
        )


@dataclass(frozen=True, slots=True)
class TimelineChangesResult:
    """Replay result returned by `TimelineStoreV4.read_changes_since`."""

    head_seq: int
    head_rev: int
    items: tuple[TimelineItemV4, ...]
    resync_reason: Literal["cursor_ahead", "cursor_behind"] | None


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


def _optional_str(value: object, name: str) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise TypeError(f"Expected str or None for {name}")


def _optional_int(value: object, name: str) -> int | None:
    if value is None or type(value) is int:
        return value
    raise TypeError(f"Expected int or None for {name}")


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _require_str(value: object, name: str) -> str:
    if isinstance(value, str):
        return value
    raise TypeError(f"Expected str for {name}")


def _require_int(value: object, name: str) -> int:
    if type(value) is int:
        return value
    raise TypeError(f"Expected int for {name}")


def _require_flag(value: object, name: str) -> bool:
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise TypeError(f"Expected 0 or 1 for {name}")


def _optional_harness(value: object) -> Harness | None:
    if value is None:
        return None
    return Harness(_require_str(value, "note_harness"))


def _row_to_item(row: object) -> tuple[TimelineItemV4, str | None]:
    if not _is_row_tuple(row) or len(row) != 19:
        raise TypeError("Malformed timeline_items row")
    (
        seq,
        rev,
        item_id,
        turn_id,
        parent_item_id,
        kind,
        status,
        note_type,
        note_harness,
        source,
        show_timestamp,
        payload,
        body_state,
        created_at,
        started_at,
        ended_at,
        inbox_id,
        meta_json,
        source_key,
    ) = row
    item = TimelineItemV4(
        seq=str(_require_int(seq, "seq")),
        rev=str(_require_int(rev, "rev")),
        item_id=_require_str(item_id, "item_id"),
        turn_id=_optional_str(turn_id, "turn_id"),
        parent_item_id=_optional_str(parent_item_id, "parent_item_id"),
        kind=TimelineItemKind(_require_str(kind, "kind")),
        status=TimelineItemStatus(_require_str(status, "status")),
        note_type=_optional_str(note_type, "note_type"),
        note_harness=_optional_harness(note_harness),
        source=_optional_str(source, "source"),
        show_timestamp=_require_flag(show_timestamp, "show_timestamp"),
        payload=_require_str(payload, "payload"),
        body_state=TimelineBodyState(_require_str(body_state, "body_state")),
        created_at=_optional_str(created_at, "created_at"),
        started_at=_optional_str(started_at, "started_at"),
        ended_at=_optional_str(ended_at, "ended_at"),
        inbox_id=_optional_int(inbox_id, "inbox_id"),
        meta=TimelineItemMeta.model_validate_json(_require_str(meta_json, "meta_json")),
    )
    return item, _optional_str(source_key, "source_key")


def _validate_write(item: TimelineItemWrite) -> str:
    meta_json = item.meta.model_dump_json()
    _ = TimelineItemV4(
        seq="1",
        rev="1",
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
    if item.source_key is not None and item.source_key == "":
        raise ValueError("source_key must be non-empty when set")
    return meta_json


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


def _trim_to_budget(
    items: list[TimelineItemV4], max_bytes: int
) -> tuple[list[TimelineItemV4], bool]:
    kept: list[TimelineItemV4] = []
    used = 0
    for item in items:
        size = len(item.model_dump_json().encode("utf-8"))
        if kept and used + size > max_bytes:
            return kept, True
        kept.append(item)
        used += size
    return kept, False


def _validate_page_args(
    *, before_seq: int | None, after_seq: int | None, limit: int, max_bytes: int
) -> None:
    if before_seq is not None and after_seq is not None:
        raise ValueError("before_seq and after_seq are mutually exclusive")
    if before_seq is not None and before_seq <= 0:
        raise ValueError("before_seq must be positive")
    if after_seq is not None and after_seq < 0:
        raise ValueError("after_seq must be non-negative")
    if not 1 <= limit <= MAX_TIMELINE_PAGE_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_TIMELINE_PAGE_LIMIT}")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")


_SELECT_COLUMNS = (
    "seq, rev, item_id, turn_id, parent_item_id, kind, status, note_type, "
    "note_harness, source, show_timestamp, payload, body_state, "
    "created_at, started_at, ended_at, inbox_id, meta_json, source_key"
)
_ASSISTANT_SCAN_BATCH = 64
# Greater than every `seq`.
_AFTER_ALL = 2**63 - 1


def _read_after_page(
    conn: sqlite3.Connection,
    head_seq: int,
    head_rev: int,
    after_seq: int,
    limit: int,
    max_bytes: int,
) -> TimelinePageResult:
    raw_rows = object_sequence(
        conn.execute(
            f"SELECT {_SELECT_COLUMNS} FROM timeline_items WHERE seq > ? ORDER BY seq ASC LIMIT ?",  # noqa: S608
            (after_seq, limit + 1),
        ).fetchall()
    )
    parsed = [_row_to_item(row)[0] for row in raw_rows[:limit]]
    kept, trimmed = _trim_to_budget(parsed, max_bytes)
    next_after = int(kept[-1].seq) if kept and (len(raw_rows) > limit or trimmed) else None
    return TimelinePageResult(head_seq, head_rev, tuple(kept), None, next_after)


def _read_before_page(
    conn: sqlite3.Connection,
    head_seq: int,
    head_rev: int,
    before_seq: int | None,
    limit: int,
    max_bytes: int,
) -> TimelinePageResult:
    if before_seq is not None:
        raw_rows = object_sequence(
            conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
                "WHERE seq < ? ORDER BY seq DESC LIMIT ?",
                (before_seq, limit + 1),
            ).fetchall()
        )
    else:
        raw_rows = object_sequence(
            conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items ORDER BY seq DESC LIMIT ?",  # noqa: S608
                (limit + 1,),
            ).fetchall()
        )
    parsed_desc = [_row_to_item(row)[0] for row in raw_rows[:limit]]
    kept_desc, trimmed = _trim_to_budget(parsed_desc, max_bytes)
    kept_asc = list(reversed(kept_desc))
    next_before = int(kept_asc[0].seq) if kept_asc and (len(raw_rows) > limit or trimmed) else None
    return TimelinePageResult(head_seq, head_rev, tuple(kept_asc), next_before, None)


def _seq_of(row: object) -> int:
    if not _is_row_tuple(row):
        raise TypeError("Malformed timeline_items row")
    return _require_int(row[0], "seq")


def _readable_items(rows: Iterable[object]) -> Iterator[TimelineItemV4]:
    """The items of `rows` without those that cannot be read.

    For what an Agent is told of its conversation. One bad row must not keep its session from
    opening or its harness from being switched."""
    for row in rows:
        try:
            item, _ = _row_to_item(row)
        except (TypeError, ValueError):
            logger.opt(exception=True).error("Timeline row {} cannot be read", _seq_of(row))
            continue
        yield item


def _is_for_user(item: TimelineItemV4) -> bool:
    """Whether this assistant message counts towards what the user has not read."""
    return (
        evaluate_assistant_visibility(item).user_facing
        or item.body_state is TimelineBodyState.UNAVAILABLE
    )


def _show_new_message(conn: sqlite3.Connection, item: TimelineItemV4) -> TimelineItemV4:
    """Show the Agent to the user when the written row is a message they have not read."""
    if item.kind is TimelineItemKind.ASSISTANT_MESSAGE and _is_for_user(item):
        show_if_unread(conn, int(item.seq))
    return item


class TimelineStoreV4:
    """Stateless repository over the Timeline v4 tables on a caller-supplied connection."""

    def head_cursor(self, conn: sqlite3.Connection) -> tuple[int, int]:
        seq_row = object_of(
            conn.execute("SELECT COALESCE(MAX(seq), 0) FROM timeline_items").fetchone
        )
        rev_row = object_of(
            conn.execute("SELECT rev FROM timeline_meta WHERE singleton = 1").fetchone
        )
        match seq_row:
            case (int() as s,) if s >= 0:
                head_seq = s
            case _:
                raise RuntimeError("Malformed timeline_items head seq")
        match rev_row:
            case None:
                head_rev = 0
            case (int() as r,) if r >= 0:
                head_rev = r
            case _:
                raise RuntimeError("Malformed timeline_meta head rev")
        return head_seq, head_rev

    def get_item(self, conn: sqlite3.Connection, item_id: str) -> TimelineItemV4 | None:
        raw = object_of(
            conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items WHERE item_id = ?",  # noqa: S608
                (item_id,),
            ).fetchone
        )
        if raw is None:
            return None
        item, _ = _row_to_item(raw)
        return item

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
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items WHERE item_id = ?",  # noqa: S608
                (item.item_id,),
            ).fetchone
        )
        if raw is None:
            return self.append_item(conn, item, before_seq=before_seq)

        existing, existing_source_key = _row_to_item(raw)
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
        _validate_page_args(
            before_seq=before_seq, after_seq=after_seq, limit=limit, max_bytes=max_bytes
        )
        head_seq, head_rev = self.head_cursor(conn)
        if after_seq is not None:
            return _read_after_page(conn, head_seq, head_rev, after_seq, limit, max_bytes)
        return _read_before_page(conn, head_seq, head_rev, before_seq, limit, max_bytes)

    def read_changes_since(
        self,
        conn: sqlite3.Connection,
        after_rev: int,
        *,
        max_rows: int = MAX_REPLAY_CHANGES,
    ) -> TimelineChangesResult:
        if after_rev < 0:
            raise ValueError("after_rev must be non-negative")
        if not 1 <= max_rows <= MAX_REPLAY_CHANGES:
            raise ValueError(f"max_rows must be between 1 and {MAX_REPLAY_CHANGES}")
        head_seq, head_rev = self.head_cursor(conn)
        if after_rev > head_rev:
            return TimelineChangesResult(head_seq, head_rev, (), "cursor_ahead")
        raw_rows = object_sequence(
            conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
                "WHERE rev > ? ORDER BY rev ASC LIMIT ?",
                (after_rev, max_rows + 1),
            ).fetchall()
        )
        if len(raw_rows) > max_rows:
            return TimelineChangesResult(head_seq, head_rev, (), "cursor_behind")
        items = tuple(_row_to_item(row)[0] for row in raw_rows)
        return TimelineChangesResult(head_seq, head_rev, items, None)

    def latest_assistant_message(
        self,
        conn: sqlite3.Connection,
        *,
        user_facing_only: bool = True,
    ) -> TimelineItemV4 | None:
        """The latest readable message, of those for the user or of all that have a text."""
        before_seq = _AFTER_ALL
        while True:
            rows = object_sequence(
                conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
                    "WHERE kind = 'assistant_message' AND seq < ? "
                    "AND (? OR payload <> '' OR body_state = 'unavailable') "
                    "ORDER BY seq DESC LIMIT ?",
                    (before_seq, user_facing_only, _ASSISTANT_SCAN_BATCH),
                ).fetchall()
            )
            for item in _readable_items(rows):
                if not user_facing_only or _is_for_user(item):
                    return item
            if len(rows) < _ASSISTANT_SCAN_BATCH:
                return None
            before_seq = _seq_of(rows[-1])

    def recent_conversation(
        self, conn: sqlite3.Connection, *, limit: int, exclude_inbox: Collection[int] = ()
    ) -> list[TimelineItemV4]:
        """The latest delivered dialogue items, newest first: what people, peers and schedules sent
        the Agent and what it answered. Platform notices, work steps and queued inputs are not
        dialogue."""
        rows = object_sequence(
            conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
                "WHERE (kind IN ('user_message', 'assistant_message') "
                "OR note_type IN ('peer_message', 'question_answer', 'scheduled_wake')) "
                "AND status <> 'pending' AND parent_item_id IS NULL "
                "AND (inbox_id IS NULL OR inbox_id NOT IN (SELECT value FROM json_each(?))) "
                "ORDER BY seq DESC LIMIT ?",
                (json.dumps(sorted(exclude_inbox)), limit),
            ).fetchall()
        )
        return list(_readable_items(rows))

    def get_item_by_inbox_id(
        self, conn: sqlite3.Connection, inbox_id: int
    ) -> TimelineItemV4 | None:
        raw = object_of(
            conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items WHERE inbox_id = ?",  # noqa: S608
                (inbox_id,),
            ).fetchone
        )
        if raw is None:
            return None
        item, _ = _row_to_item(raw)
        return item

    def get_item_by_seq(self, conn: sqlite3.Connection, seq: int) -> TimelineItemV4 | None:
        raw = object_of(
            conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items WHERE seq = ?",  # noqa: S608
                (seq,),
            ).fetchone
        )
        if raw is None:
            return None
        item, _ = _row_to_item(raw)
        return item

    def get_item_by_source_key(
        self, conn: sqlite3.Connection, source_key: str
    ) -> TimelineItemV4 | None:
        raw = object_of(
            conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items WHERE source_key = ?",  # noqa: S608
                (source_key,),
            ).fetchone
        )
        if raw is None:
            return None
        item, _ = _row_to_item(raw)
        return item

    def latest_assistant_message_seq(
        self, conn: sqlite3.Connection, *, user_facing_only: bool = True
    ) -> int:
        if user_facing_only:
            item = self.latest_assistant_message(conn, user_facing_only=True)
            return 0 if item is None else int(item.seq)
        row = object_of(
            conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM timeline_items WHERE kind = 'assistant_message'"
            ).fetchone
        )
        match row:
            case (int() as seq,) if seq >= 0:
                return seq
            case _:
                raise RuntimeError("Malformed timeline_items assistant seq")

    def latest_item_seq(self, conn: sqlite3.Connection) -> int:
        row = object_of(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM timeline_items").fetchone)
        match row:
            case (int() as seq,) if seq >= 0:
                return seq
            case _:
                raise RuntimeError("Malformed timeline_items latest seq")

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
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items WHERE inbox_id = ?",  # noqa: S608
                (inbox_id,),
            ).fetchone
        )
        if raw is None:
            return None
        existing, _ = _row_to_item(raw)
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
                f"SELECT {_SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
                "WHERE status IN ('pending', 'streaming') AND status = 'streaming' "
                "AND turn_id IS NOT ? ORDER BY seq",
                (running_turn,),
            ).fetchall()
        )
        closed: list[TimelineItemV4] = []
        for row in rows:
            item, _ = _row_to_item(row)
            rev = _next_rev(conn)
            status = TimelineItemStatus.INTERRUPTED
            _ = conn.execute(
                "UPDATE timeline_items SET rev = ?, status = ? WHERE item_id = ?",
                (rev, status.value, item.item_id),
            )
            closed.append(item.model_copy(update={"rev": str(rev), "status": status}))
        return tuple(closed)
