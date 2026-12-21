"""Read an Agent's committed `assistant_message` history from Timeline v4."""

from __future__ import annotations

from datetime import datetime
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import TypedDict
from uuid import UUID

from base.api_contracts.conversation.timeline_v4 import TimelineBodyState
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.domain.to_user.delivery.read_state import read_state


class HistoryEntry(TypedDict):
    publication_id: str
    created_at: str
    content: str | None
    reply_unavailable: bool
    seen: bool


class HistoryUnavailableError(RuntimeError): ...


def read_history(
    writes: HostLocalWrites,
    agent: UUID,
    *,
    after_id: int,
    limit: int,
) -> list[HistoryEntry]:
    try:
        with writes.local_history_snapshot(agent) as (conn, _):
            return _read_rows(conn, after_id=after_id, limit=limit)
    except (OSError, SQLiteError, ValueError) as exc:
        raise HistoryUnavailableError("agent history is unavailable") from exc


def _read_rows(conn: Connection, *, after_id: int, limit: int) -> list[HistoryEntry]:
    seen = read_state(conn).seen_seq
    rows = object_sequence(
        conn.execute(
            """
            SELECT seq, created_at, payload, body_state
            FROM timeline_items
            WHERE kind = 'assistant_message' AND user_facing = 1 AND seq > ?
            ORDER BY seq ASC LIMIT ?
            """,
            (after_id, limit),
        ).fetchall()
    )
    entries: list[HistoryEntry] = []
    for row in rows:
        match row:
            case (int() as seq, str() as created_at, str() as payload, str() as body_state):
                _ = datetime.fromisoformat(created_at)
                unavailable = body_state == TimelineBodyState.UNAVAILABLE.value
                entries.append(
                    {
                        "publication_id": str(seq),
                        "created_at": created_at,
                        "content": None if unavailable else payload,
                        "reply_unavailable": unavailable,
                        "seen": seq <= seen,
                    }
                )
            case _:
                raise ValueError("Malformed timeline assistant_message row")
    return entries
