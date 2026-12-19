"""The stored per-agent sequence ordering live Chat timeline rows.

`agent_timeline_row` indexes every written timeline row by one monotonic `seq`
allocated in the same write transaction. The sequence orders pages, read state
and last-message comparisons; inbox and publication identities remain the row
references for quotes, history and links.
"""

from __future__ import annotations

from dataclasses import dataclass
from sqlite3 import Connection
from typing import Final, Literal

from base.host.boundary.untyped import object_of

TimelineRowKind = Literal["inbox", "publication", "reply", "cli_turn"]
PublicationTimelineKind = Literal["publication", "reply", "cli_turn"]

_TABLE: Final = """
CREATE TABLE IF NOT EXISTS agent_timeline_row (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('inbox', 'publication', 'reply', 'cli_turn')),
    inbox_id INTEGER REFERENCES host_inbox (id),
    publication_id INTEGER REFERENCES agent_publications (id),
    CHECK (
        (kind = 'inbox' AND inbox_id IS NOT NULL AND publication_id IS NULL)
        OR (
            kind IN ('publication', 'reply', 'cli_turn')
            AND publication_id IS NOT NULL AND inbox_id IS NULL
        )
    )
) STRICT
"""
_INDEXES: Final = (
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_timeline_row_inbox
    ON agent_timeline_row (inbox_id) WHERE inbox_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_timeline_row_publication
    ON agent_timeline_row (publication_id) WHERE publication_id IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_timeline_row_publication_seq
    ON agent_timeline_row (seq) WHERE publication_id IS NOT NULL
    """,
)


@dataclass(frozen=True, slots=True)
class TimelineRow:
    """One stored sequence row: its monotonic position and owning reference."""

    seq: int
    kind: TimelineRowKind
    inbox_id: int | None = None
    publication_id: int | None = None


def install_timeline_row_schema(conn: Connection) -> None:
    _ = conn.execute(_TABLE)
    for statement in _INDEXES:
        _ = conn.execute(statement)


def record_inbox_timeline_row(conn: Connection, inbox_id: int) -> int:
    """Allocate the inbox row's sequence in the caller's write transaction."""
    return _insert(conn, "inbox", inbox_id=inbox_id)


def record_publication_timeline_row(
    conn: Connection, publication_id: int, kind: PublicationTimelineKind
) -> int:
    """Allocate a publication event's sequence in the caller's write transaction."""
    return _insert(conn, kind, publication_id=publication_id)


def _insert(
    conn: Connection,
    kind: TimelineRowKind,
    *,
    inbox_id: int | None = None,
    publication_id: int | None = None,
) -> int:
    match object_of(
        conn.execute(
            "INSERT INTO agent_timeline_row (kind, inbox_id, publication_id) "
            "VALUES (?, ?, ?) RETURNING seq",
            (kind, inbox_id, publication_id),
        ).fetchone
    ):
        case (int() as seq,):
            return seq
        case _:
            raise RuntimeError("agent timeline row insert did not return a sequence")


def latest_timeline_seq(conn: Connection) -> int:
    match object_of(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM agent_timeline_row").fetchone):
        case (int() as seq,):
            return seq
        case _:
            raise ValueError("Malformed timeline sequence")


def latest_publication_seq(conn: Connection) -> int:
    match object_of(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM agent_timeline_row WHERE publication_id IS NOT NULL"
        ).fetchone
    ):
        case (int() as seq,):
            return seq
        case _:
            raise ValueError("Malformed publication timeline sequence")


def publication_timeline_seq(conn: Connection, publication_id: int) -> int | None:
    match object_of(
        conn.execute(
            "SELECT seq FROM agent_timeline_row WHERE publication_id = ?", (publication_id,)
        ).fetchone
    ):
        case (int() as seq,):
            return seq
        case None:
            return None
        case _:
            raise ValueError("Malformed publication timeline sequence")
