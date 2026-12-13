# meiva:link gateway/docs/entry-points.md

import re
from datetime import datetime
from sqlite3 import Connection
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from base.host.boundary.untyped import object_of

_MAX_BYTES = 2 << 20
_MAX_MESSAGES = 4096
_UTC_TEXT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_prior_chat_messages (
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

_SCOPE = "FROM owner_prior_chat_messages WHERE agent = ? AND generation = ?"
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
        if not isinstance(value, str) or _UTC_TEXT.fullmatch(value) is None:
            raise ValueError("Prior messages require an RFC 3339 UTC timestamp")
        return datetime.fromisoformat(value)

    def wire(self) -> dict[str, str]:
        return {
            "id": self.id,
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at.isoformat(),
        }


_ROWS = TypeAdapter(list[tuple[int, str, str, str, str]])


def install_prior_chat_schema(conn: Connection) -> None:
    _ = conn.execute(_SCHEMA)


def _verify_bounds(conn: Connection, scope: tuple[str, int]) -> None:
    summary = object_of(
        conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(length(CAST(content AS BLOB))), 0) " + _SCOPE, scope
        ).fetchone
    )
    match summary:
        case (int() as count, int() as size) if count <= _MAX_MESSAGES and size <= _MAX_BYTES:
            return
        case _:
            raise ValueError("Prior messages exceed the read limits")


def _verified_messages(rows: list[tuple[int, str, str, str, str]]) -> list[dict[str, str]]:
    ids: set[str] = set()
    previous: datetime | None = None
    result: list[dict[str, str]] = []
    for position, row in enumerate(rows, start=1):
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
    return result


def read_prior_chat(conn: Connection, agent: UUID, generation: int) -> list[dict[str, str]]:
    exists = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'owner_prior_chat_messages'"
        ).fetchone
    )
    if exists is None:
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
