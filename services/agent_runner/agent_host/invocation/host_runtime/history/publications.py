"""Read an Agent's committed publication history in canonical order."""

from __future__ import annotations

from sqlite3 import Connection
from typing import TypedDict
from uuid import UUID

from base.agents.to_user.delivery.read_state import read_state
from base.host.boundary.untyped import object_sequence
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites


class HistoryEntry(TypedDict):
    publication_id: str
    created_at: str
    content: str | None
    reply_unavailable: bool
    seen: bool


def read_history(
    writes: HostLocalWrites,
    agent: UUID,
    *,
    after_id: int,
    limit: int,
) -> list[HistoryEntry]:
    with writes.local_history_snapshot(agent) as (conn, _):
        return _read_rows(conn, after_id=after_id, limit=limit)


def _read_rows(conn: Connection, *, after_id: int, limit: int) -> list[HistoryEntry]:
    seen = read_state(conn).seen_id
    rows = object_sequence(
        conn.execute(
            "SELECT id, created_at, content FROM agent_publications "
            "WHERE id > ? ORDER BY id LIMIT ?",
            (after_id, limit),
        ).fetchall()
    )
    return [_entry(row, seen=seen) for row in rows]


def _entry(row: object, *, seen: int) -> HistoryEntry:
    match row:
        case (int() as publication_id, str() as created_at, (str() | None) as content):
            if publication_id < 1:
                raise ValueError("publication history row has an invalid id")
            return {
                "publication_id": str(publication_id),
                "created_at": created_at,
                "content": content,
                "reply_unavailable": content is None,
                "seen": publication_id <= seen,
            }
        case _:
            raise ValueError("publication history row is malformed")
