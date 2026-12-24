"""The one way in which a settlement writes to the timeline, and what the timeline still lacks.

Turns, settled inputs and stops are recorded in tables of their own; the timeline only shows them.
A write that shows something runs in a savepoint of the transaction that records it. When the
timeline refuses it, the record is committed all the same and `host_timeline_backlog` says what is
missing: a turn, whose rows come from its record again, or an item that is recorded nowhere else.
The Host tries again after each later turn, when a session ends and at its next start.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from sqlite3 import Connection

from pydantic import TypeAdapter

from base.api_contracts.conversation.timeline_v4 import TimelineItemV4
from base.host.boundary.untyped import object_of, object_sequence
from base.log import logger
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

_STORE = TimelineStoreV4()
_ITEM = TypeAdapter(TimelineItemWrite)


@dataclass(frozen=True, slots=True)
class NotShown:
    reason: str

    @classmethod
    def because(cls, error: Exception) -> NotShown:
        return cls(storable(f"{type(error).__name__}: {error}"))


def storable(text: str) -> str:
    """An error text can name a path that is no valid Unicode, which SQLite does not store."""
    return text.encode("utf-8", "backslashreplace").decode()


def show[T](conn: Connection, what: str, write: Callable[[], T]) -> T | NotShown:
    """Do `write`, which only shows what the current transaction records; undo it when it fails.

    An error that ends the whole transaction, such as a full disk, is raised: then nothing was
    recorded either."""
    if not conn.in_transaction:
        raise ValueError("The timeline shows a record in the transaction that writes it")
    _ = conn.execute("SAVEPOINT shown")
    try:
        shown = write()
    except Exception as error:
        _ = conn.execute("ROLLBACK TO shown")
        _ = conn.execute("RELEASE shown")
        logger.opt(exception=error).error("The timeline does not show {}", what)
        return NotShown.because(error)
    _ = conn.execute("RELEASE shown")
    return shown


def has_final_row(conn: Connection, item_id: str) -> bool:
    """Whether a projected turn wrote this row, so that a live step must not write it again."""
    existing = _STORE.get_item(conn, item_id)
    return (
        existing is not None
        and existing.turn_id is not None
        and read_projected_turn(conn, existing.turn_id) is not None
    )


def show_item(conn: Connection, item: TimelineItemWrite) -> TimelineItemV4 | None:
    """Write an item that has no other record. None when its row is already final, or when the
    timeline refuses it: then the backlog keeps the item as it is now."""
    item = replace(item, payload=storable(item.payload))

    def write() -> TimelineItemV4 | None:
        return None if has_final_row(conn, item.item_id) else _STORE.upsert_item(conn, item)

    shown = show(conn, f"item {item.item_id}", write)
    if not isinstance(shown, NotShown):
        _ = conn.execute("DELETE FROM host_timeline_backlog WHERE item_id = ?", (item.item_id,))
        return shown
    _ = conn.execute(
        "INSERT INTO host_timeline_backlog (item_id, item_json, reason) VALUES (?, ?, ?) "
        "ON CONFLICT (item_id) DO UPDATE SET item_json = excluded.item_json, "
        "reason = excluded.reason",
        (item.item_id, _ITEM.dump_json(item).decode(), shown.reason),
    )
    return None


def show_missing_items(conn: Connection) -> None:
    rows = object_sequence(
        conn.execute(
            "SELECT id, item_id, item_json FROM host_timeline_backlog "
            "WHERE item_id IS NOT NULL ORDER BY id"
        ).fetchall()
    )
    for row in rows:
        match row:
            case (int(), str() as item_id, str() as encoded):
                item = show(conn, f"item {item_id}", lambda raw=encoded: _ITEM.validate_json(raw))
                if not isinstance(item, NotShown):
                    _ = show_item(conn, item)
            case _:
                raise ValueError("Malformed timeline backlog row")


def record_missing_turn(conn: Connection, turn_key: str, missing: NotShown) -> None:
    _ = conn.execute(
        "INSERT INTO host_timeline_backlog (turn_key, reason) VALUES (?, ?) "
        "ON CONFLICT (turn_key) DO UPDATE SET reason = excluded.reason",
        (turn_key, missing.reason),
    )


def forget_missing_turn(conn: Connection, turn_key: str) -> bool:
    """The turn is shown; whether it was missing."""
    found = conn.execute("DELETE FROM host_timeline_backlog WHERE turn_key = ?", (turn_key,))
    return found.rowcount > 0


def missing_turns(conn: Connection) -> tuple[str, ...]:
    keys: list[str] = []
    for row in object_sequence(
        conn.execute(
            "SELECT turn_key FROM host_timeline_backlog WHERE turn_key IS NOT NULL ORDER BY id"
        ).fetchall()
    ):
        match row:
            case (str() as key,):
                keys.append(key)
            case _:
                raise ValueError("Malformed timeline backlog row")
    return tuple(keys)


def has_missing_items(conn: Connection) -> bool:
    found = conn.execute("SELECT 1 FROM host_timeline_backlog WHERE item_id IS NOT NULL LIMIT 1")
    return object_of(found.fetchone) is not None
