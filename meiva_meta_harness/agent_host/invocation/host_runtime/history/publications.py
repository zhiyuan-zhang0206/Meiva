"""Read an Agent's committed publication history in canonical order."""

from __future__ import annotations

from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import TypedDict
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.domain.to_user.delivery.read_state import read_state
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import (
    StoredPublicationEvent,
    publications_after,
)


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
    return [
        _entry(event, seen=seen)
        for event in publications_after(conn, after_id=after_id, limit=limit)
    ]


def _entry(event: StoredPublicationEvent, *, seen: int) -> HistoryEntry:
    publication = event.publication
    return {
        "publication_id": str(publication.id),
        "created_at": publication.created_at.isoformat(),
        "content": publication.content,
        "reply_unavailable": publication.content is None,
        "seen": event.timeline_seq <= seen,
    }
