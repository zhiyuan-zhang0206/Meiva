import re
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection
from typing import Annotated, Literal, TypedDict
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from base.api_contracts.runtime_event import MAX_SEQ
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of

_MAX_BYTES = 2 << 20
_MAX_MESSAGES = 4096
_PAGE_MESSAGES = 64
_CURSOR = re.compile(
    r"([0-9a-f]{64}):([1-9][0-9]{0,18}):([0-9a-f]{64}):([1-9][0-9]{0,18}):([0-9a-f]{64})"
)
_UTC_TEXT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_prior_chat_messages (
    agent TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 0),
    position INTEGER NOT NULL CHECK (position > 0),
    id TEXT NOT NULL CHECK (length(id) = 64 AND id NOT GLOB '*[^0-9a-f]*'),
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL CHECK (length(CAST(content AS BLOB)) > 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (agent, generation, position),
    UNIQUE (agent, generation, id)
) STRICT, WITHOUT ROWID
"""

_SCOPE = "FROM host_prior_chat_messages WHERE agent = ? AND generation = ?"
_PROJECTION = ("position", "id", "role", "content", "created_at")


class _PriorMessage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    position: int
    id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    role: Literal["user", "assistant"]
    content: Annotated[str, Field(min_length=1)]
    created_at: AwareDatetime

    @field_validator("created_at", mode="before")
    @classmethod
    def utc_timestamp(cls, value: object) -> datetime:
        return _read_timestamp(value)

    def wire(self) -> dict[str, str]:
        return {
            "id": self.id,
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at.isoformat(),
        }


_ROWS = TypeAdapter(list[tuple[int, str, str, str, str]])
_WINDOW = TypeAdapter(list[tuple[int, int]])
type _AnchorRow = tuple[int, str, str]
_ANCHOR: TypeAdapter[_AnchorRow | None] = TypeAdapter(_AnchorRow | None)


class PriorChatPage(TypedDict):
    prior_messages: list[dict[str, str]]
    next_before_prior_id: str | None


class PriorChatCursorStaleError(ValueError):
    pass


class PriorChatPageUnavailableError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _Cursor:
    scope_sha256: str
    tail: tuple[int, str]
    edge: tuple[int, str]

    @classmethod
    def parse(cls, value: str) -> "_Cursor":
        match = _CURSOR.fullmatch(value)
        if match is None:
            raise ValueError("Invalid prior message cursor")
        scope, tail_pos, tail_id, edge_pos, edge_id = match.groups()
        tail, edge = int(tail_pos), int(edge_pos)
        if not 1 < edge <= tail <= MAX_SEQ:
            raise ValueError("Invalid prior message cursor positions")
        return cls(scope, (tail, tail_id), (edge, edge_id))

    def wire(self) -> str:
        tail_pos, tail_id = self.tail
        edge_pos, edge_id = self.edge
        return f"{self.scope_sha256}:{tail_pos}:{tail_id}:{edge_pos}:{edge_id}"


def _read_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or _UTC_TEXT.fullmatch(value) is None:
        raise ValueError("Prior messages require an RFC 3339 UTC timestamp")
    return datetime.fromisoformat(value)


def install_prior_chat_schema(conn: Connection) -> None:
    _ = migrate_agent_db(conn)
    _ = conn.execute(_SCHEMA)


def _verify_bounds(conn: Connection, scope: tuple[str, int]) -> None:
    summary = object_of(
        conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(content_size), 0) FROM ("
            "SELECT length(CAST(content AS BLOB)) AS content_size "
            "FROM host_prior_chat_messages WHERE agent = ? AND generation = ? LIMIT ?)",
            (*scope, _MAX_MESSAGES + 1),
        ).fetchone
    )
    match summary:
        case (int() as count, int() as size) if count <= _MAX_MESSAGES and size <= _MAX_BYTES:
            return
        case _:
            raise ValueError("Prior messages exceed the read limits")


def _verified_messages(
    rows: list[tuple[int, str, str, str, str]],
    *,
    first_position: int = 1,
    through: str | None = None,
) -> list[dict[str, str]]:
    ids: set[str] = set()
    previous: datetime | None = None
    result: list[dict[str, str]] = []
    for position, row in enumerate(rows, start=first_position):
        message = _PriorMessage.model_validate(dict(zip(_PROJECTION, row, strict=True)))
        if (
            message.position != position
            or message.id in ids
            or (previous is not None and previous > message.created_at)
        ):
            raise ValueError("Prior messages must be unique and in chronological sequence")
        ids.add(message.id)
        previous = message.created_at
        result.append(message.wire())
    if through is not None and previous is not None and previous > _read_timestamp(through):
        raise ValueError("Prior messages are out of order across pages")
    return result


def _has_prior_table(conn: Connection) -> bool:
    return (
        object_of(
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_prior_chat_messages'"
            ).fetchone
        )
        is not None
    )


def read_latest_prior_reply(conn: Connection, agent: UUID, generation: int) -> str | None:
    if not _has_prior_table(conn):
        return None
    scope = (str(agent), generation)
    rows = _ROWS.validate_python(
        conn.execute(
            "SELECT position, id, role, content, created_at "
            + _SCOPE
            + " AND role = 'assistant' ORDER BY position DESC LIMIT 1",
            scope,
        ).fetchall(),
        strict=True,
    )
    if not rows:
        return None
    if len(rows[0][3].encode()) > _MAX_BYTES:
        raise PriorChatPageUnavailableError("Prior assistant reply exceeds the read limit")
    return _verified_messages(rows, first_position=rows[0][0])[0]["content"]


def read_prior_chat_reply(
    conn: Connection, agent: UUID, generation: int, message_id: str
) -> str | None:
    if not _has_prior_table(conn):
        return None
    row = object_of(
        conn.execute(
            "SELECT content, created_at "
            + _SCOPE
            + " AND id=? AND role='assistant' AND length(CAST(content AS BLOB)) BETWEEN 1 AND ?",
            (str(agent), generation, message_id, _MAX_BYTES),
        ).fetchone
    )
    match row:
        case (str() as content, str() as created_at):
            _ = _read_timestamp(created_at)
            return content
        case _:
            return None


def read_prior_chat_role(
    conn: Connection, agent: UUID, generation: int, message_id: str
) -> Literal["user", "assistant"] | None:
    if not _has_prior_table(conn):
        return None
    row = object_of(
        conn.execute(
            "SELECT role, created_at, length(CAST(content AS BLOB)) " + _SCOPE + " AND id=?",
            (str(agent), generation, message_id),
        ).fetchone
    )
    match row:
        case (str() as role, str() as created_at, int() as size) if 0 < size <= _MAX_BYTES:
            _ = _read_timestamp(created_at)
            if role == "user":
                return "user"
            return "assistant" if role == "assistant" else None
        case _:
            return None


def read_prior_chat(conn: Connection, agent: UUID, generation: int) -> list[dict[str, str]]:
    if not _has_prior_table(conn):
        return []
    scope = (str(agent), generation)
    _verify_bounds(conn, scope)
    rows = _ROWS.validate_python(
        conn.execute(
            "SELECT position, id, role, content, created_at " + _SCOPE + " ORDER BY position", scope
        ).fetchall(),
        strict=True,
    )
    return _verified_messages(rows)


def _read_tail(conn: Connection, scope: tuple[str, int]) -> _AnchorRow | None:
    if not _has_prior_table(conn):
        return None
    return _ANCHOR.validate_python(
        conn.execute(
            "SELECT position, id, created_at " + _SCOPE + " ORDER BY position DESC LIMIT 1", scope
        ).fetchone(),
        strict=True,
    )


def _before_edge(
    conn: Connection, scope: tuple[str, int], scope_sha256: str, tail: _AnchorRow, cursor: _Cursor
) -> _AnchorRow:
    if cursor.scope_sha256 != scope_sha256 or cursor.tail != tail[:2]:
        raise PriorChatCursorStaleError("Prior message cursor no longer matches the import")
    edge = _ANCHOR.validate_python(
        conn.execute(
            "SELECT position, id, created_at " + _SCOPE + " AND position = ?",
            (*scope, cursor.edge[0]),
        ).fetchone(),
        strict=True,
    )
    if edge is None or cursor.edge != edge[:2]:
        raise PriorChatCursorStaleError("Prior message cursor no longer matches the page boundary")
    return edge


def _bounded_floor(conn: Connection, scope: tuple[str, int], ceiling: int) -> int:
    candidates = _WINDOW.validate_python(
        conn.execute(
            "SELECT position, length(CAST(content AS BLOB)) "
            + _SCOPE
            + " AND position <= ? ORDER BY position DESC LIMIT ?",
            (*scope, ceiling, _PAGE_MESSAGES),
        ).fetchall(),
        strict=True,
    )
    size = 0
    floor = ceiling + 1
    for position, length in candidates:
        if position != floor - 1:
            raise PriorChatPageUnavailableError("Prior message positions are not contiguous")
        if size + length > _MAX_BYTES:
            break
        size += length
        floor = position
    if floor > ceiling:
        raise PriorChatPageUnavailableError("Prior message is missing or exceeds the page limit")
    return floor


def read_prior_chat_page(
    conn: Connection, agent: UUID, generation: int, before: str
) -> PriorChatPage:
    cursor = None if before == "latest" else _Cursor.parse(before)
    scope = (str(agent), generation)
    tail = _read_tail(conn, scope)
    if tail is None:
        if cursor is not None:
            raise PriorChatCursorStaleError("Prior message cursor has no matching import")
        return PriorChatPage(prior_messages=[], next_before_prior_id=None)

    scope_sha256 = sha256(f"{agent}:{generation}".encode()).hexdigest()
    edge = None if cursor is None else _before_edge(conn, scope, scope_sha256, tail, cursor)
    ceiling = tail[0] if edge is None else edge[0] - 1
    floor = _bounded_floor(conn, scope, ceiling)
    rows = _ROWS.validate_python(
        conn.execute(
            "SELECT position, id, role, content, created_at "
            + _SCOPE
            + " AND position BETWEEN ? AND ? ORDER BY position",
            (*scope, floor, ceiling),
        ).fetchall(),
        strict=True,
    )
    messages = _verified_messages(
        rows, first_position=floor, through=None if edge is None else edge[2]
    )
    next_cursor = _Cursor(scope_sha256, tail[:2], (floor, messages[0]["id"])) if floor > 1 else None
    return PriorChatPage(
        prior_messages=messages,
        next_before_prior_id=None if next_cursor is None else next_cursor.wire(),
    )
