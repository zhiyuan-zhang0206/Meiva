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
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MAX_PUBLICATION_ID: Final = 2**63 - 1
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

_PRESENT: Final = _SELECT + (
    "WHERE id > ? AND (content IS NOT NULL OR runtime_source_key IS NOT NULL) "
)
_PRESENT_OLDEST: Final = _PRESENT + "ORDER BY id ASC LIMIT ?"
_PRESENT_NEWEST: Final = _PRESENT + "ORDER BY id DESC LIMIT ?"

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


# meiva:link base/agents/to_user/delivery/README.md
def import_publications(
    conn: sqlite3.Connection, rows: Iterable[StoredPublication]
) -> list[StoredPublication]:
    batch = [normalized_publication(row) for row in rows]
    for row in batch:
        if not 0 < row.id <= MAX_PUBLICATION_ID:
            raise ValueError("An imported publication needs a legacy id in 1..2**63-1")
    plan = _plan(conn, batch)
    for row, inserted in zip(batch, plan, strict=True):
        if inserted:
            _ = conn.execute(_INSERT, (row.id, *_values(row)))
    return [replace(row, replayed=not inserted) for row, inserted in zip(batch, plan, strict=True)]


def has_present_publication_after(conn: sqlite3.Connection, seen_id: int) -> bool:
    cursor = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM agent_publications WHERE id > ? "
        "AND (content IS NOT NULL OR runtime_source_key IS NOT NULL))",
        (seen_id,),
    )
    return object_of(cursor.fetchone) == (1,)


def read_present_publications(
    conn: sqlite3.Connection, *, after_id: int, limit: int, newest: bool
) -> list[StoredPublication]:
    cursor = conn.execute(_PRESENT_NEWEST if newest else _PRESENT_OLDEST, (after_id, limit))
    rows = [_stored(row) for row in object_sequence(cursor.fetchall())]
    return rows[::-1] if newest else rows


def read_publications(
    conn: sqlite3.Connection, *, after_id: int = 0, limit: int
) -> list[StoredPublication]:
    cursor = conn.execute(
        _SELECT + "WHERE id > ? ORDER BY id LIMIT ?",
        (after_id, limit),
    )
    return [_stored(row) for row in object_sequence(cursor.fetchall())]


def _plan(conn: sqlite3.Connection, batch: list[StoredPublication]) -> list[bool]:
    seen: dict[int, StoredPublication] = {}
    keys: dict[str, int] = {}
    plan: list[bool] = []
    for row in batch:
        by_id = seen.get(row.id) or _fetch(conn, "WHERE id = ?", row.id)
        by_key_id = keys.get(row.source_key)
        by_key = _fetch(conn, "WHERE source_key = ?", row.source_key) if by_key_id is None else None
        key_id = by_key_id if by_key is None else by_key.id
        if by_id is None and key_id is None:
            plan.append(True)
            seen[row.id], keys[row.source_key] = row, row.id
        elif by_id is not None and key_id == row.id and _unreplayed(by_id) == _unreplayed(row):
            plan.append(False)
        else:
            raise PublicationKeyConflictError(row.id if by_id is not None else key_id or row.id)
    return plan


def _unreplayed(row: StoredPublication) -> StoredPublication:
    return replace(row, replayed=False)


def validate_publication(row: StoredPublication) -> None:
    _ = normalized_publication(row)


def normalized_publication(row: StoredPublication) -> StoredPublication:
    _validate_identity(row)
    try:
        canonical = replace(row, created_at=row.created_at.astimezone(UTC))
    except OverflowError as error:
        raise ValueError("A publication timestamp has no UTC representation") from error
    message = PublishMessage(content=row.content, suggestions=list(row.suggestions))
    if row.mode not in ("naive", "prefix", "sdk") or message.content != row.content:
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
        or row.mode == "sdk"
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


def _append(conn: sqlite3.Connection, wanted: StoredPublication) -> StoredPublication:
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


def _mode(value: str) -> PublicationMode:
    match value:
        case "naive" | "prefix" | "sdk":
            return value
        case _:
            raise ValueError("Malformed publication mode")
