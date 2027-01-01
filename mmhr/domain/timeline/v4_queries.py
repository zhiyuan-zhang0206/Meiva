"""Read-only SQLite queries over Timeline v4 (`timeline_meta` and `timeline_items`)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from typing import Literal

from base.api_contracts.conversation.timeline.timeline_v4 import (
    RunStateFrame,
    TimelineItemV4,
    TimelinePageV4,
)
from base.host.boundary.untyped import object_of, object_sequence
from base.log import logger
from mmhr.domain.timeline.v4_codec import (
    SELECT_COLUMNS,
    is_for_user,
    row_to_item,
    seq_of,
    trim_to_budget,
    validate_page_args,
)

_ASSISTANT_SCAN_BATCH = 64
# Greater than every `seq`.
_AFTER_ALL = 2**63 - 1


# Older delivery lanes persisted steps under their 32-hex running selection. The record
# projection gives each committed step its durable turn key. Match the original live
# selection and provider provenance together so attached sessions and Host notices keep
# their own row identities.
_RECORD_ITEM = """(
    status <> 'streaming'
    AND (turn_id IS NULL OR length(turn_id) <> 32 OR turn_id GLOB '*[^0-9a-f]*'
         OR json_extract(meta_json, '$.provider_turn_id') IS NULL)
)"""


def read_record_item(conn: sqlite3.Connection, item_id: str) -> TimelineItemV4 | None:
    """Read a settled source for a quote, excluding rows left by the old managed preview."""
    return read_item_where(
        conn,
        f"SELECT {SELECT_COLUMNS} FROM timeline_items WHERE item_id = ? AND {_RECORD_ITEM}",  # noqa: S608
        item_id,
    )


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
            active_turn_inbox_ids=run.active_turn_inbox_ids,
            server_now=server_now,
        )


@dataclass(frozen=True, slots=True)
class TimelineChangesResult:
    """Replay result returned by `TimelineStoreV4.read_changes_since`."""

    head_seq: int
    head_rev: int
    items: tuple[TimelineItemV4, ...]
    resync_reason: Literal["cursor_ahead", "cursor_behind"] | None


def _readable_items(rows: Iterable[object]) -> Iterator[TimelineItemV4]:
    """The items of `rows` without those that cannot be read.

    For what an Agent is told of its conversation. One bad row must not keep its session from
    opening or its harness from being switched."""
    for row in rows:
        try:
            item, _ = row_to_item(row)
        except (TypeError, ValueError):
            logger.opt(exception=True).error("Timeline row {} cannot be read", seq_of(row))
            continue
        yield item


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
            f"SELECT {SELECT_COLUMNS} FROM timeline_items WHERE seq > ? ORDER BY seq ASC LIMIT ?",  # noqa: S608
            (after_seq, limit + 1),
        ).fetchall()
    )
    parsed = [row_to_item(row)[0] for row in raw_rows[:limit]]
    kept, trimmed = trim_to_budget(parsed, max_bytes)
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
                f"SELECT {SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
                "WHERE seq < ? ORDER BY seq DESC LIMIT ?",
                (before_seq, limit + 1),
            ).fetchall()
        )
    else:
        raw_rows = object_sequence(
            conn.execute(
                f"SELECT {SELECT_COLUMNS} FROM timeline_items ORDER BY seq DESC LIMIT ?",  # noqa: S608
                (limit + 1,),
            ).fetchall()
        )
    parsed_desc = [row_to_item(row)[0] for row in raw_rows[:limit]]
    kept_desc, trimmed = trim_to_budget(parsed_desc, max_bytes)
    kept_asc = list(reversed(kept_desc))
    next_before = int(kept_asc[0].seq) if kept_asc and (len(raw_rows) > limit or trimmed) else None
    return TimelinePageResult(head_seq, head_rev, tuple(kept_asc), next_before, None)


def head_cursor(conn: sqlite3.Connection) -> tuple[int, int]:
    seq_row = object_of(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM timeline_items").fetchone)
    rev_row = object_of(conn.execute("SELECT rev FROM timeline_meta WHERE singleton = 1").fetchone)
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


def read_item_where(conn: sqlite3.Connection, sql: str, param: str | int) -> TimelineItemV4 | None:
    raw = object_of(conn.execute(sql, (param,)).fetchone)
    if raw is None:
        return None
    item, _ = row_to_item(raw)
    return item


def read_page(
    conn: sqlite3.Connection,
    *,
    before_seq: int | None = None,
    after_seq: int | None = None,
    limit: int,
    max_bytes: int,
) -> TimelinePageResult:
    validate_page_args(before_seq=before_seq, after_seq=after_seq, limit=limit, max_bytes=max_bytes)
    head_seq, head_rev = head_cursor(conn)
    if after_seq is not None:
        return _read_after_page(conn, head_seq, head_rev, after_seq, limit, max_bytes)
    return _read_before_page(conn, head_seq, head_rev, before_seq, limit, max_bytes)


def read_changes_since(
    conn: sqlite3.Connection,
    after_rev: int,
    *,
    max_rows: int,
    max_replay_changes: int,
) -> TimelineChangesResult:
    if after_rev < 0:
        raise ValueError("after_rev must be non-negative")
    if not 1 <= max_rows <= max_replay_changes:
        raise ValueError(f"max_rows must be between 1 and {max_replay_changes}")
    head_seq, head_rev = head_cursor(conn)
    if after_rev > head_rev:
        return TimelineChangesResult(head_seq, head_rev, (), "cursor_ahead")
    raw_rows = object_sequence(
        conn.execute(
            f"SELECT {SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
            "WHERE rev > ? ORDER BY rev ASC LIMIT ?",
            (after_rev, max_rows + 1),
        ).fetchall()
    )
    if len(raw_rows) > max_rows:
        return TimelineChangesResult(head_seq, head_rev, (), "cursor_behind")
    items = tuple(row_to_item(row)[0] for row in raw_rows)
    return TimelineChangesResult(head_seq, head_rev, items, None)


def latest_assistant_message(
    conn: sqlite3.Connection,
    *,
    user_facing_only: bool = True,
) -> TimelineItemV4 | None:
    """The latest readable message, of those for the user or of all that have a text."""
    before_seq = _AFTER_ALL
    while True:
        rows = object_sequence(
            conn.execute(
                f"SELECT {SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
                "WHERE kind = 'assistant_message' AND seq < ? "
                f"AND {_RECORD_ITEM} AND (? OR payload <> '' OR body_state = 'unavailable') "
                "ORDER BY seq DESC LIMIT ?",
                (before_seq, user_facing_only, _ASSISTANT_SCAN_BATCH),
            ).fetchall()
        )
        for item in _readable_items(rows):
            if not user_facing_only or is_for_user(item):
                return item
        if len(rows) < _ASSISTANT_SCAN_BATCH:
            return None
        before_seq = seq_of(rows[-1])


def recent_conversation(
    conn: sqlite3.Connection, *, limit: int, exclude_inbox: Collection[int] = ()
) -> list[TimelineItemV4]:
    """The latest delivered dialogue items, newest first: what people, peers and schedules sent
    the Agent and what it answered. Platform notices, work steps and queued inputs are not
    dialogue."""
    rows = object_sequence(
        conn.execute(
            f"SELECT {SELECT_COLUMNS} FROM timeline_items "  # noqa: S608
            "WHERE (kind IN ('user_message', 'assistant_message') "
            "OR note_type IN ('peer_message', 'question_answer', 'scheduled_wake')) "
            "AND status <> 'pending' AND parent_item_id IS NULL "
            "AND (inbox_id IS NULL OR inbox_id NOT IN (SELECT value FROM json_each(?))) "
            "ORDER BY seq DESC LIMIT ?",
            (json.dumps(sorted(exclude_inbox)), limit),
        ).fetchall()
    )
    return list(_readable_items(rows))


def latest_assistant_message_seq(conn: sqlite3.Connection, *, user_facing_only: bool = True) -> int:
    if user_facing_only:
        item = latest_assistant_message(conn, user_facing_only=True)
        return 0 if item is None else int(item.seq)
    row = object_of(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM timeline_items WHERE kind = 'assistant_message' "  # noqa: S608
            f"AND {_RECORD_ITEM}"
        ).fetchone
    )
    match row:
        case (int() as seq,) if seq >= 0:
            return seq
        case _:
            raise RuntimeError("Malformed timeline_items assistant seq")


def latest_item_seq(conn: sqlite3.Connection) -> int:
    row = object_of(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM timeline_items").fetchone)
    match row:
        case (int() as seq,) if seq >= 0:
            return seq
        case _:
            raise RuntimeError("Malformed timeline_items latest seq")
