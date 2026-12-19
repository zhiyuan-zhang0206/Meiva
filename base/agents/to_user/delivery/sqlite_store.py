import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import TypeAdapter

from base.agents.to_user.delivery.timeline_row import (
    PublicationTimelineKind,
    install_timeline_row_schema,
    record_publication_timeline_row,
)
from base.api_contracts.user_delivery import PublishMessage
from base.host.boundary.untyped import object_of, object_sequence

PublicationMode = Literal["naive", "prefix"]
_KEY_BYTES: Final = 32
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MAX_PUBLICATION_ID: Final = 2**63 - 1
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
_SELECT_AFTER: Final = (
    "SELECT p.id, p.source_key, p.runtime_source_key, p.mode, p.content, p.suggestions, "
    "p.created_at, r.seq FROM agent_publications AS p "
    "LEFT JOIN agent_timeline_row AS r ON r.publication_id = p.id "
    "WHERE p.id > ? ORDER BY p.id LIMIT ?"
)

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS agent_publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL UNIQUE CHECK (source_key <> ''),
    runtime_source_key BLOB CHECK (runtime_source_key IS NULL OR length(runtime_source_key) = 32),
    mode TEXT NOT NULL CHECK (mode IN ('naive', 'prefix')),
    content TEXT,
    suggestions TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    CHECK (runtime_source_key IS NULL OR content IS NULL)
)
"""


class PublicationKeyConflictError(ValueError):
    def __init__(self, publication_id: int) -> None:
        self.publication_id = publication_id
        super().__init__("This publication key already identifies a different publication")


class PublicationIdExhaustedError(RuntimeError): ...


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


@dataclass(frozen=True, slots=True)
class StoredPublicationEvent:
    publication: StoredPublication
    timeline_seq: int


def ensure_publication_schema(conn: sqlite3.Connection) -> None:
    _ = conn.execute(_SCHEMA)
    install_timeline_row_schema(conn)


def latest_publication_id(conn: sqlite3.Connection) -> int:
    match object_of(conn.execute("SELECT MAX(id) FROM agent_publications").fetchone):
        case (int() as latest,):
            return latest
        case _:
            return 0


def has_publication_reference(conn: sqlite3.Connection, reference: str) -> bool:
    """Check a publication's business key or canonical decimal ID for a quotable body."""
    publication_id = None
    if reference.isascii() and reference.isdecimal() and len(reference) <= 19:
        numeric = int(reference)
        if 0 < numeric <= MAX_PUBLICATION_ID and str(numeric) == reference:
            publication_id = numeric
    return (
        conn.execute(
            """
            SELECT 1 FROM agent_publications
            WHERE (source_key = ? OR id = ?)
              AND (content IS NOT NULL OR runtime_source_key IS NOT NULL)
            LIMIT 1
            """,
            (reference, publication_id),
        ).fetchone()
        is not None
    )


def append_publication_reference(
    conn: sqlite3.Connection,
    business_key: str,
    runtime_source_key: bytes,
    *,
    mode: PublicationMode,
    created_at: datetime,
    timeline_kind: Literal["reply", "cli_turn"] = "reply",
) -> StoredPublication:
    if len(runtime_source_key) != _KEY_BYTES:
        raise ValueError("Expected a canonical automatic reply reference")
    return _append(
        conn,
        StoredPublication(0, business_key, mode, created_at, runtime_source_key=runtime_source_key),
        timeline_kind=timeline_kind,
    )


def append_inline_publication(
    conn: sqlite3.Connection,
    key: str,
    content: str,
    *,
    created_at: datetime,
    suggestions: tuple[str, ...] = (),
) -> StoredPublication:
    return _append(
        conn,
        StoredPublication(
            0,
            key,
            "naive",
            created_at,
            content=content,
            suggestions=suggestions,
        ),
        timeline_kind="publication",
    )


def publication_by_key(conn: sqlite3.Connection, key: str) -> StoredPublication | None:
    return _fetch(conn, "WHERE source_key = ?", key)


def publication_by_id(conn: sqlite3.Connection, publication_id: int) -> StoredPublication | None:
    return _fetch(conn, "WHERE id = ?", publication_id)


def inline_publications_before(
    conn: sqlite3.Connection, before: int, limit: int
) -> list[StoredPublication]:
    rows = object_sequence(
        conn.execute(
            _SELECT + "WHERE content IS NOT NULL AND id <= ? ORDER BY id DESC LIMIT ?",
            (min(before - 1, MAX_PUBLICATION_ID), limit),
        ).fetchall()
    )
    return [_stored(row) for row in rows]


def publications_after(
    conn: sqlite3.Connection, after_id: int, limit: int
) -> list[StoredPublicationEvent]:
    rows = object_sequence(conn.execute(_SELECT_AFTER, (after_id, limit)).fetchall())
    return [_stored_event(row) for row in rows]


def normalized_publication(row: StoredPublication) -> StoredPublication:
    _validate_identity(row)
    try:
        canonical = replace(row, created_at=row.created_at.astimezone(UTC))
    except OverflowError as error:
        raise ValueError("A publication timestamp has no UTC representation") from error
    message = PublishMessage(content=row.content, suggestions=list(row.suggestions))
    if row.mode not in ("naive", "prefix") or message.content != row.content:
        raise ValueError("Malformed publication")
    if row.runtime_source_key is not None:
        _validate_reference(row)
    return canonical


def _validate_identity(row: StoredPublication) -> None:
    if not isinstance(row.source_key, str) or not row.source_key:
        raise ValueError("A publication needs a business key")
    if row.created_at.utcoffset() is None:
        raise ValueError("A publication needs a timestamp with a valid UTC offset")
    if not isinstance(row.id, int) or isinstance(row.id, bool):
        raise TypeError("A publication id must be an integer")
    if row.content is not None and not isinstance(row.content, str):
        raise TypeError("Publication content must be text")


def _validate_reference(row: StoredPublication) -> None:
    if (
        type(row.runtime_source_key) is not bytes
        or len(row.runtime_source_key) != _KEY_BYTES
        or row.content is not None
    ):
        raise ValueError("Expected a canonical automatic reply reference")


def _values(row: StoredPublication) -> tuple[object, ...]:
    return (
        row.source_key,
        row.runtime_source_key,
        row.mode,
        row.content,
        json.dumps(row.suggestions),
        row.created_at.isoformat(),
    )


def _fetch(conn: sqlite3.Connection, where: str, key: object) -> StoredPublication | None:
    fetched = object_of(conn.execute(_SELECT + where, (key,)).fetchone)
    return None if fetched is None else _stored(fetched)


def _append(
    conn: sqlite3.Connection,
    wanted: StoredPublication,
    *,
    timeline_kind: PublicationTimelineKind,
) -> StoredPublication:
    wanted = normalized_publication(wanted)
    stored = _fetch(conn, "WHERE source_key = ?", wanted.source_key)
    if stored is None:
        if latest_publication_id(conn) >= MAX_PUBLICATION_ID:
            raise PublicationIdExhaustedError(
                "No publication id is left after the imported maximum"
            )
        _ = conn.execute(_INSERT_AUTO, _values(wanted))
        stored = _fetch(conn, "WHERE source_key = ?", wanted.source_key)
        if stored is None:
            raise LookupError("publication vanished inside its own transaction")
        _ = record_publication_timeline_row(conn, stored.id, timeline_kind)
        return stored
    if replace(stored, id=0, created_at=_EPOCH) != replace(wanted, id=0, created_at=_EPOCH):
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


def _stored_event(row: object) -> StoredPublicationEvent:
    match row:
        case (
            int() as pid,
            str() as key,
            (bytes() | None) as ref,
            str() as mode,
            (str() | None) as content,
            str() as suggestions,
            str() as at,
            int() as timeline_seq,
        ):
            publication = normalized_publication(
                _stored((pid, key, ref, mode, content, suggestions, at))
            )
            return StoredPublicationEvent(publication, timeline_seq)
        case _:
            raise ValueError("Malformed publication row")


def _mode(value: str) -> PublicationMode:
    match value:
        case "naive" | "prefix":
            return value
        case _:
            raise ValueError("Malformed publication mode")
