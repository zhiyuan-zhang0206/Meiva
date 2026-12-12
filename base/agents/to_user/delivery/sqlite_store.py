import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import TypeAdapter

from base.api_contracts.user_delivery import PublishMessage
from base.host.boundary.untyped import object_of, object_sequence

PublicationMode = Literal["naive", "prefix", "sdk"]
_KEY_BYTES: Final = 32
_INSERT: Final = (
    "INSERT INTO agent_publications "
    "(id, source_key, runtime_source_key, mode, content, suggestions, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?)"
)
_INSERT_AUTO: Final = (
    "INSERT INTO agent_publications "
    "(source_key, runtime_source_key, mode, content, suggestions, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)
_SUGGESTIONS: Final = TypeAdapter(tuple[str, ...])
_SELECT: Final = (
    "SELECT id, source_key, runtime_source_key, mode, content, suggestions, created_at "
    "FROM agent_publications "
)

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS agent_publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL UNIQUE CHECK (source_key <> ''),
    runtime_source_key BLOB CHECK (runtime_source_key IS NULL OR length(runtime_source_key) = 32),
    mode TEXT NOT NULL CHECK (mode IN ('naive', 'prefix', 'sdk')),
    content TEXT,
    suggestions TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    CHECK (runtime_source_key IS NULL OR (content IS NULL AND mode IN ('naive', 'prefix')))
)
"""


class PublicationKeyConflictError(ValueError):
    def __init__(self, publication_id: int) -> None:
        self.publication_id = publication_id
        super().__init__("This publication key already identifies a different publication")


@dataclass(frozen=True, slots=True)
class StoredPublication:
    id: int
    source_key: str
    mode: PublicationMode
    created_at: datetime
    runtime_source_key: bytes | None = None
    content: str | None = None
    suggestions: tuple[str, ...] = ()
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
    mode: PublicationMode,
    created_at: datetime,
) -> StoredPublication:
    if len(runtime_source_key) != _KEY_BYTES or mode == "sdk":
        raise ValueError("Expected a canonical automatic reply reference")
    return _append(
        conn,
        StoredPublication(0, business_key, mode, created_at, runtime_source_key=runtime_source_key),
    )


def append_publication_content(
    conn: sqlite3.Connection,
    business_key: str,
    content: str,
    *,
    mode: PublicationMode,
    suggestions: tuple[str, ...] = (),
    created_at: datetime,
) -> StoredPublication:
    if not content:
        raise ValueError("Inline publication content must be non-empty")
    return _append(
        conn,
        StoredPublication(
            0, business_key, mode, created_at, content=content, suggestions=suggestions
        ),
    )


def import_publications(
    conn: sqlite3.Connection, rows: Iterable[StoredPublication]
) -> list[StoredPublication]:
    return [_import(conn, row) for row in rows]


def read_publications(
    conn: sqlite3.Connection, *, after_id: int = 0, limit: int
) -> list[StoredPublication]:
    cursor = conn.execute(
        _SELECT + "WHERE id > ? ORDER BY id LIMIT ?",
        (after_id, limit),
    )
    return [_stored(row) for row in object_sequence(cursor.fetchall())]


def _import(conn: sqlite3.Connection, row: StoredPublication) -> StoredPublication:
    if row.id < 1:
        raise ValueError("An imported publication needs its legacy id")
    _validate(row)
    by_id = _fetch(conn, "WHERE id = ?", row.id)
    by_key = _fetch(conn, "WHERE source_key = ?", row.source_key)
    if by_id is None and by_key is None:
        _ = conn.execute(_INSERT, (row.id, *_values(row)))
        return replace(row, replayed=False)
    if by_id is None or by_key is None or _unreplayed(by_id) != _unreplayed(row):
        raise PublicationKeyConflictError((by_id or by_key or row).id)
    return replace(by_id, replayed=True)


def _unreplayed(row: StoredPublication) -> StoredPublication:
    return replace(row, replayed=False)


def _validate(row: StoredPublication) -> None:
    if not row.source_key or row.created_at.tzinfo is None:
        raise ValueError("A publication needs a business key and an aware timestamp")
    message = PublishMessage(content=row.content, suggestions=list(row.suggestions))
    if row.mode not in ("naive", "prefix", "sdk") or message.content != row.content:
        raise ValueError("Malformed publication")
    if row.runtime_source_key is not None and (
        len(row.runtime_source_key) != _KEY_BYTES or row.content is not None or row.mode == "sdk"
    ):
        raise ValueError("Expected a canonical automatic reply reference")


def _values(row: StoredPublication) -> tuple[object, ...]:
    return (
        row.source_key,
        row.runtime_source_key,
        row.mode,
        row.content,
        json.dumps(row.suggestions),
        row.created_at.astimezone(UTC).isoformat(),
    )


def _fetch(conn: sqlite3.Connection, where: str, key: object) -> StoredPublication | None:
    fetched = object_of(conn.execute(_SELECT + where, (key,)).fetchone)
    return None if fetched is None else _stored(fetched)


def _append(conn: sqlite3.Connection, wanted: StoredPublication) -> StoredPublication:
    _validate(wanted)
    stored = _fetch(conn, "WHERE source_key = ?", wanted.source_key)
    if stored is None:
        _ = conn.execute(_INSERT_AUTO, _values(wanted))
        stored = _fetch(conn, "WHERE source_key = ?", wanted.source_key)
        if stored is None:
            raise LookupError("publication vanished inside its own transaction")
        return stored
    if replace(stored, id=0) != replace(wanted, id=0):
        raise PublicationKeyConflictError(stored.id)
    return replace(stored, replayed=True)


def _stored(row: object) -> StoredPublication:
    match row:
        case (
            int() as pid,
            str() as key,
            bytes() | None as ref,
            str() as mode,
            str() | None as content,
            str() as suggestions,
            str() as at,
        ):
            return StoredPublication(
                pid,
                key,
                _mode(mode),
                datetime.fromisoformat(at),
                runtime_source_key=ref,
                content=content,
                suggestions=_SUGGESTIONS.validate_json(suggestions),
            )
        case _:
            raise ValueError("Malformed publication row")


def _mode(value: str) -> PublicationMode:
    match value:
        case "naive" | "prefix" | "sdk":
            return value
        case _:
            raise ValueError("Malformed publication mode")
