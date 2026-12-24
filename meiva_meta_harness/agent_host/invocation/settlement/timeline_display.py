"""The one way in which a settlement writes to the timeline.

Turns, settled inputs and stops are recorded in tables of their own; the timeline only shows them.
A write that shows something runs in a savepoint of the transaction that records it. When the
timeline refuses it, the record is committed all the same, the log has the reason, and a note on the
timeline takes the place of what is missing. That note, or a recorded turn that no row names, is
also how the Host knows what to show later.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from sqlite3 import Connection
from typing import Final

from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.host.boundary.untyped import object_of, object_sequence
from base.log import logger
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

_STORE = TimelineStoreV4()
_NOT_SHOWN: Final = "status:failed"
# meiva:link ui/web/src/components/timeline/model/marker-classify.ts
_NOW_SHOWN: Final = "now_shown"
# The columns of `idx_timeline_items_note_type` come first.
_OPEN_NOTE: Final = (
    "kind = 'system_note' AND note_harness IS NULL AND note_type = 'platform_notice' "
    f"AND source = '{_NOT_SHOWN}' AND item_id GLOB '*:not-shown'"
)


@dataclass(frozen=True, slots=True)
class NotShown:
    """The timeline refused a write. The log has the reason."""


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
        return NotShown()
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


def show_step(conn: Connection, item: TimelineItemWrite) -> TimelineItemV4 | None:
    """Write a step of the running turn. None when its row is already final, or when the timeline
    refuses it: the record shows it when the turn has completed."""

    def write() -> TimelineItemV4 | None:
        return None if has_final_row(conn, item.item_id) else _STORE.upsert_item(conn, item)

    shown = show(conn, f"item {item.item_id}", write)
    return None if isinstance(shown, NotShown) else shown


def show_notice(conn: Connection, item: TimelineItemWrite) -> bool:
    """Write a notice that is recorded nowhere else, or a word in its place when it is refused.

    Returns whether the notice itself is shown."""
    item = replace(item, payload=storable(item.payload))
    shown = show(conn, f"notice {item.item_id}", lambda: _STORE.upsert_item(conn, item))
    if isinstance(shown, NotShown):
        note_missing(
            conn,
            item.item_id,
            "A notice from the host could not be shown here.",
            created_at=item.created_at,
        )
        return False
    note_shown(conn, item.item_id)
    return True


def _note_id(missing_id: str) -> str:
    return f"{missing_id}:not-shown"


def note_missing(
    conn: Connection,
    missing_id: str,
    text: str,
    *,
    turn_id: str | None = None,
    created_at: str | None = None,
    provider_turn_id: str | None = None,
) -> None:
    """Say on the timeline that something is missing here, once for each `missing_id`."""

    def write() -> None:
        existing = _STORE.get_item(conn, _note_id(missing_id))
        if existing is not None and existing.source == _NOT_SHOWN:
            return
        _ = _STORE.upsert_item(
            conn,
            TimelineItemWrite(
                item_id=_note_id(missing_id),
                turn_id=turn_id,
                kind=TimelineItemKind.SYSTEM_NOTE,
                # A final status could not be taken back once the missing part is shown.
                status=TimelineItemStatus.INTERRUPTED,
                note_type="platform_notice",
                source=_NOT_SHOWN,
                show_timestamp=True,
                payload=text,
                created_at=created_at,
                meta=TimelineItemMeta(provider_turn_id=provider_turn_id),
            ),
        )

    _ = show(conn, f"the note that {missing_id} is missing", write)


def oldest_missing(conn: Connection, first_id: str, end_id: str) -> TimelineItemV4 | None:
    """The first note about something missing whose id is in the range from `first_id`."""
    row = object_of(
        conn.execute(
            f"SELECT item_id FROM timeline_items WHERE {_OPEN_NOTE} "  # noqa: S608
            "AND item_id >= ? AND item_id < ? ORDER BY seq LIMIT 1",
            (first_id, end_id),
        ).fetchone
    )
    match row:
        case None:
            return None
        case (str() as item_id,):
            return _STORE.get_item(conn, item_id)
        case _:
            raise ValueError("Malformed timeline item id")


def missing_place(conn: Connection, missing_id: str) -> int | None:
    """Where the note about something missing stands, if there is one."""
    note = _STORE.get_item(conn, _note_id(missing_id))
    return None if note is None else int(note.seq)


def note_shown(conn: Connection, missing_id: str) -> None:
    """Take back the note about something that is shown now.

    A client that has the row cannot be told to drop it, so it gets a source that is hidden."""

    def write() -> None:
        note = _STORE.get_item(conn, _note_id(missing_id))
        if note is None or note.source == _NOW_SHOWN:
            return
        _ = _STORE.upsert_item(
            conn,
            TimelineItemWrite(
                item_id=note.item_id,
                turn_id=note.turn_id,
                kind=note.kind,
                status=note.status,
                note_type=note.note_type,
                source=_NOW_SHOWN,
                show_timestamp=note.show_timestamp,
                payload="What was missing here is shown now.",
                created_at=note.created_at,
                meta=note.meta,
            ),
        )

    _ = show(conn, f"that {missing_id} is no longer missing", write)


def missing_turns(conn: Connection) -> tuple[str, ...]:
    """The recorded turns that the timeline does not show in full, oldest first.

    A note says so. When not even the note could be written, no row names the turn: that counts for
    turns with an input that ended after every turn that a row does name. An older one had nothing
    to show."""
    rows = conn.execute(
        f"""
        SELECT turn_key FROM host_projected_turns t
        WHERE turn_key IN (SELECT turn_id FROM timeline_items WHERE {_OPEN_NOTE}) OR (
            origin = 'input' AND reply_item_id IS NULL
            AND NOT EXISTS (SELECT 1 FROM timeline_items WHERE turn_id = t.turn_key)
            AND COALESCE(ended_at, started_at) > COALESCE((
                SELECT COALESCE(ended_at, started_at) FROM host_projected_turns named
                WHERE EXISTS (SELECT 1 FROM timeline_items WHERE turn_id = named.turn_key)
                ORDER BY COALESCE(ended_at, started_at) DESC LIMIT 1
            ), '')
        )
        ORDER BY COALESCE(ended_at, started_at), turn_key
        """  # noqa: S608
    )
    keys: list[str] = []
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as key,):
                keys.append(key)
            case _:
                raise ValueError("Malformed projected turn key")
    return tuple(keys)
