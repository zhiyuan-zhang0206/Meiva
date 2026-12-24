"""Which inputs are settled: no turn takes them again.

A closed turn settles the inputs it took. A turn the user stopped may leave no record that closes
it, so the stop settles its inputs itself. An input that a turn took, but whose outcome the record
does not tell, may have been worked on, so it is settled too, and the timeline names it. A record
that cannot be read at all settles nothing: its inputs wait until it can.
"""

from collections.abc import Collection
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.agent_host.invocation.settlement.timeline_display import show, show_notice
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.timeline.mapping import normalize_utc_iso
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

_STORE = TimelineStoreV4()
# Whether the `host_inbox` row of the surrounding query is settled.
INPUT_IS_SETTLED = (
    "(EXISTS (SELECT 1 FROM host_projected_turn_inputs WHERE inbox_id = host_inbox.id) "
    "OR EXISTS (SELECT 1 FROM host_stopped_input WHERE inbox_id = host_inbox.id))"
)
# Enough of a message for its reader to recognize it.
_EXCERPT_CHARS = 80


def settle_without_record(conn: Connection, inbox_ids: Collection[int], at: str | None) -> None:
    """Settle inputs that the harness's record may never close, also on the timeline."""
    if not conn.in_transaction:
        raise ValueError("Settled inputs require the current transaction")
    _ = conn.executemany(
        "INSERT INTO host_stopped_input (inbox_id) VALUES (?) ON CONFLICT DO NOTHING",
        [(inbox_id,) for inbox_id in inbox_ids],
    )

    def complete() -> None:
        for inbox_id in inbox_ids:
            _ = _STORE.mark_inbox_completed(conn, inbox_id, ended_at=at, promote_to_tail=True)

    _ = show(conn, named_inputs(inbox_ids), complete)


def settled_inputs_shown_as_waiting(conn: Connection) -> tuple[int, ...]:
    """The inputs settled without a turn whose timeline row did not hear of it.

    The row of an input that a turn took belongs to that turn, and is written with it."""
    rows = conn.execute(
        # The first condition is the one of `idx_timeline_items_active`.
        "SELECT inbox_id FROM timeline_items t "
        "WHERE t.status IN ('pending', 'streaming') AND t.status = 'pending' "
        "AND inbox_id IN (SELECT inbox_id FROM host_stopped_input) "
        "AND inbox_id NOT IN (SELECT inbox_id FROM host_projected_turn_inputs) ORDER BY inbox_id"
    )
    inbox_ids: list[int] = []
    for row in object_sequence(rows.fetchall()):
        match row:
            case (int() as inbox_id,):
                inbox_ids.append(inbox_id)
            case _:
                raise ValueError("Malformed inbox id")
    return tuple(inbox_ids)


def show_settled_inputs(conn: Connection, at: datetime) -> None:
    """Close the rows of those inputs where they are: what came after them stays after them."""
    shown = normalize_utc_iso(at.isoformat())
    for inbox_id in settled_inputs_shown_as_waiting(conn):
        _ = show(
            conn,
            named_inputs((inbox_id,)),
            lambda settled=inbox_id: _STORE.mark_inbox_completed(conn, settled, ended_at=shown),
        )


def is_settled(conn: Connection, inbox_id: int) -> bool:
    row = object_of(
        conn.execute(
            f"SELECT 1 FROM host_inbox WHERE id = ? AND {INPUT_IS_SETTLED}",  # noqa: S608
            (inbox_id,),
        ).fetchone
    )
    return row is not None


def is_stopped(conn: Connection, inbox_id: int) -> bool:
    """Whether the input was settled without a turn that holds it: the user stopped its turn, or
    the timeline has named it as uncertain."""
    row = object_of(
        conn.execute("SELECT 1 FROM host_stopped_input WHERE inbox_id = ?", (inbox_id,)).fetchone
    )
    return row is not None


def named_inputs(inbox_ids: Collection[int]) -> str:
    return "inbox " + ", ".join(f"#{inbox_id}" for inbox_id in inbox_ids)


def _shown_input(conn: Connection, agent: UUID, inbox_id: int) -> str:
    fact = read_inbound_fact(conn, agent, inbox_id)
    name = named_inputs((inbox_id,))
    if fact is None or fact.kind not in (InboxKind.USER, InboxKind.PEER):
        return name
    text = " ".join(fact.content.split())
    shown = text if len(text) <= _EXCERPT_CHARS else f"{text[:_EXCERPT_CHARS]}…"
    return f"{name}: {shown}" if shown else name


def settle_uncertain_inputs(
    conn: Connection,
    agent: UUID,
    inbox_ids: Collection[int],
    at: datetime,
    *,
    told: Collection[int] = (),
) -> None:
    """Settle the inputs whose outcome the record does not tell, and name them on the timeline.

    `told` are the ones that a stop note names already."""
    uncertain = tuple(item for item in sorted(inbox_ids) if not is_settled(conn, item))
    shown = normalize_utc_iso(at.isoformat())
    settle_without_record(conn, uncertain, shown)
    untold = tuple(item for item in uncertain if item not in told)
    if not untold:
        return
    text = (
        "The harness record does not tell how far the Agent got with the messages below, so they "
        f"were not run again:\n\n{_listed(conn, agent, untold)}\n\nCheck what was done, and send "
        "again what is still needed."
    )
    _write_note(conn, f"input-not-rerun:{untold[0]}", text, shown)


def note_undecided_inputs(
    conn: Connection, agent: UUID, inbox_ids: Collection[int], at: datetime
) -> None:
    """Name the inputs that wait because the record that decides about them cannot be read."""
    waiting = tuple(sorted(inbox_ids))
    if not waiting:
        return
    text = (
        "The harness record could not be read, so the host cannot tell whether the Agent got the "
        f"messages below:\n\n{_listed(conn, agent, waiting)}\n\nThey are not lost, and you do not "
        "need to send them again. The host reads the record again before it opens the next session, "
        "and delivers what the Agent did not get."
    )
    _write_note(conn, f"input-undecided:{waiting[0]}", text, normalize_utc_iso(at.isoformat()))


def _listed(conn: Connection, agent: UUID, inbox_ids: Collection[int]) -> str:
    return "\n".join(f"- {_shown_input(conn, agent, item)}" for item in inbox_ids)


def _write_note(conn: Connection, item_id: str, text: str, at: str | None) -> None:
    _ = show_notice(
        conn,
        TimelineItemWrite(
            item_id=item_id,
            kind=TimelineItemKind.SYSTEM_NOTE,
            status=TimelineItemStatus.FAILED,
            note_type="platform_notice",
            source="status:failed",
            show_timestamp=True,
            payload=text,
            created_at=at,
        ),
    )
