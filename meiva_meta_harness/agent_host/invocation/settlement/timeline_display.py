"""The one way in which a settlement writes to the timeline.

Turns, settled inputs and stops are recorded in tables of their own; the timeline only shows them.
A write that shows something runs in a savepoint of the transaction that records it. When the
timeline refuses it, the record is committed all the same, the log has the reason, and a note on the
timeline takes the place of what is missing. The note is only for the reader: what the Host still has
to show follows from the records.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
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
from meiva_meta_harness.agent_host.invocation.projected_turn import ProviderTurn
from meiva_meta_harness.agent_host.invocation.provider.records.call_order import (
    PlacedOutput,
    call_place,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

_STORE = TimelineStoreV4()
_NOT_SHOWN: Final = "status:failed"
# meiva:link ui/web/src/components/timeline/model/marker-classify.ts
_NOW_SHOWN: Final = "now_shown"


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


def open_rows(conn: Connection) -> dict[str, int]:
    """Where the rows stand that show a step or a reply that still runs, by item id."""
    # The first condition is the one of `idx_timeline_items_active`.
    found = conn.execute(
        "SELECT item_id, seq FROM timeline_items "
        "WHERE status IN ('pending', 'streaming') AND status = 'streaming'"
    )
    places: dict[str, int] = {}
    for row in object_sequence(found.fetchall()):
        match row:
            case (str() as item_id, int() as seq):
                places[item_id] = seq
            case _:
                raise RuntimeError("Malformed open timeline row")
    return places


def around_open_rows[T](conn: Connection, write: Callable[[], T]) -> T | None:
    """Do `write` unless it moves a row that is still open; then undo it and return None.

    Whoever watches such a row appends to the revision they have, and a row that moves gets a new
    one."""
    before = open_rows(conn)
    _ = conn.execute("SAVEPOINT placed")
    try:
        written = write()
        after = open_rows(conn)
        moved = any(after.get(item_id, seq) != seq for item_id, seq in before.items())
    except BaseException:
        _ = conn.execute("ROLLBACK TO placed")
        _ = conn.execute("RELEASE placed")
        raise
    if moved:
        _ = conn.execute("ROLLBACK TO placed")
    _ = conn.execute("RELEASE placed")
    return None if moved else written


def close_open_rows(conn: Connection) -> None:
    """Close the rows that a turn left open, for a caller who knows that no turn runs."""
    _ = show(
        conn, "that steps are over", lambda: _STORE.interrupt_streaming(conn, running_turn=None)
    )


def _last_outputs(conn: Connection, call: TimelineItemWrite) -> Iterator[PlacedOutput]:
    """The outputs of the turn of `call` that stand last, the last one first. An input that waits
    has no place yet."""
    # The store holds every time in UTC with its offset.
    made = call.ended_at or call.started_at
    found = conn.execute(
        "SELECT item_id, kind, turn_id, status, ended_at FROM timeline_items "
        "WHERE status <> 'pending' ORDER BY seq DESC"
    )
    while (row := object_of(found.fetchone)) is not None:
        match row:
            case (
                str() as item_id,
                TimelineItemKind.TOOL_CALL_OUTPUT.value,
                (str() | None) as turn,
                str() as status,
                (str() | None) as ended_at,
            ) if turn == call.turn_id:
                running = status == TimelineItemStatus.STREAMING.value or (
                    ended_at is not None
                    and made is not None
                    and datetime.fromisoformat(ended_at) > datetime.fromisoformat(made)
                )
                yield PlacedOutput(item_id, running)
            case _:
                return


def show_step(
    conn: Connection, item: TimelineItemWrite, *, beside: Collection[str] = ()
) -> tuple[TimelineItemV4, ...]:
    """Write a step of the running turn, and return the rows that changed, its own last.

    A new call stands with the calls `beside` it, those of the same model message, so the outputs
    behind it move down by one place. Nothing is written when the row is already final, or when the
    timeline refuses it: the record shows it when the turn has completed."""

    def write() -> tuple[TimelineItemV4, ...]:
        if has_final_row(conn, item.item_id):
            return ()
        new_call = (
            item.kind is TimelineItemKind.TOOL_CALL and _STORE.get_item(conn, item.item_id) is None
        )
        place = call_place(_last_outputs(conn, item), beside) if new_call else None
        output = None if place is None else _STORE.get_item(conn, place)
        if output is None:
            return (_STORE.upsert_item(conn, item),)
        _, seen = _STORE.head_cursor(conn)
        before = _STORE.make_room(conn, int(output.seq), 1)
        moved = _STORE.read_changes_since(conn, seen).items
        return (*moved, _STORE.upsert_item(conn, item, before_seq=before))

    shown = show(conn, f"item {item.item_id}", write)
    return () if isinstance(shown, NotShown) else shown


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
    provider_turn: ProviderTurn | None = None,
    created_at: str | None = None,
    place: Callable[[], int | None] = lambda: None,
) -> None:
    """Say on the timeline that something is missing here, once for each `missing_id`.

    The note holds the place of what is missing, so it belongs to the same turn. A new one goes
    directly before the row at `place`, or to the end (also if making room fails)."""
    attempted_placed = False

    def write(*, placed: bool) -> None:
        nonlocal attempted_placed
        existing = _STORE.get_item(conn, _note_id(missing_id))
        if existing is not None and existing.source == _NOT_SHOWN:
            return
        before = None if not placed or existing is not None else place()
        attempted_placed = before is not None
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
                meta=(
                    TimelineItemMeta()
                    if provider_turn is None
                    else TimelineItemMeta(
                        session_id=provider_turn.session_id,
                        provider_turn_id=provider_turn.provider_turn_id,
                    )
                ),
            ),
            before_seq=None if before is None else _STORE.make_room(conn, before, 1),
        )

    shown = show(conn, f"the note that {missing_id} is missing", lambda: write(placed=True))
    if isinstance(shown, NotShown) and attempted_placed:
        _ = show(conn, f"the note that {missing_id} is missing", lambda: write(placed=False))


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
