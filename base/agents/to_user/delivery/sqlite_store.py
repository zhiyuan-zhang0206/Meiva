import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

from base.host.boundary.untyped import object_of

ReferenceMode = Literal["naive", "prefix"]
_MODES: Final = ("naive", "prefix")
_KEY_BYTES: Final = 32

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS agent_publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL UNIQUE CHECK (source_key <> ''),
    runtime_source_key BLOB NOT NULL CHECK (length(runtime_source_key) = 32),
    mode TEXT NOT NULL CHECK (mode IN ('naive', 'prefix')),
    created_at TEXT NOT NULL
)
"""


class PublicationKeyConflictError(ValueError):
    def __init__(self, publication_id: int) -> None:
        self.publication_id = publication_id
        super().__init__("This publication key already identifies a different reference")


@dataclass(frozen=True, slots=True)
class PublicationRef:
    id: int
    source_key: str
    runtime_source_key: bytes
    mode: ReferenceMode
    created_at: datetime
    replayed: bool = False


def ensure_publication_schema(conn: sqlite3.Connection) -> None:
    _ = conn.execute(_SCHEMA)


def latest_publication_id(conn: sqlite3.Connection) -> int:
    match object_of(conn.execute("SELECT MAX(id) FROM agent_publications").fetchone):
        case (int() as latest,):
            return latest
        case _:
            return 0


def append_publication_reference(
    conn: sqlite3.Connection,
    business_key: str,
    runtime_source_key: bytes,
    *,
    mode: ReferenceMode,
    created_at: datetime,
) -> PublicationRef:
    if len(runtime_source_key) != _KEY_BYTES or mode not in _MODES or not business_key:
        raise ValueError("Expected a canonical automatic reply reference")
    if created_at.tzinfo is None:
        raise ValueError("created_at must be timezone-aware")
    cursor = conn.execute(
        "INSERT INTO agent_publications (source_key, runtime_source_key, mode, created_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT (source_key) DO NOTHING",
        (business_key, runtime_source_key, mode, created_at.astimezone(UTC).isoformat()),
    )
    stored = _by_key(conn, business_key)
    if stored.runtime_source_key != runtime_source_key or stored.mode != mode:
        raise PublicationKeyConflictError(stored.id)
    return PublicationRef(
        stored.id,
        stored.source_key,
        stored.runtime_source_key,
        stored.mode,
        stored.created_at,
        replayed=cursor.rowcount == 0,
    )


def read_publication_refs(
    conn: sqlite3.Connection, *, after_id: int = 0, limit: int
) -> list[PublicationRef]:
    rows = conn.execute(
        "SELECT id, source_key, runtime_source_key, mode, created_at FROM agent_publications "
        "WHERE id > ? ORDER BY id LIMIT ?",
        (after_id, limit),
    ).fetchall()
    return [_ref(row) for row in rows]


def _by_key(conn: sqlite3.Connection, business_key: str) -> PublicationRef:
    row = conn.execute(
        "SELECT id, source_key, runtime_source_key, mode, created_at FROM agent_publications "
        "WHERE source_key = ?",
        (business_key,),
    ).fetchone()
    if row is None:
        raise LookupError("publication vanished inside its own transaction")
    return _ref(row)


def _ref(row: object) -> PublicationRef:
    match row:
        case (int() as pid, str() as key, bytes() as ref, "naive" | "prefix" as mode, str() as at):
            return PublicationRef(pid, key, ref, mode, datetime.fromisoformat(at))
        case _:
            raise ValueError("Malformed publication row")
