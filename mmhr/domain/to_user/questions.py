"""The open questions of one Agent, read from its `host_questions`."""

from datetime import datetime
from sqlite3 import Connection

from pydantic import TypeAdapter

from base.api_contracts.conversation.questions.open_question import PendingQuestion
from base.host.boundary.untyped import object_of, object_sequence

_ID_ROWS = TypeAdapter(list[tuple[int]])


def read_open_questions(conn: Connection) -> list[PendingQuestion]:
    """The pending questions of one Agent, newest last, read inside the caller's connection."""
    rows = object_sequence(
        conn.execute(
            "SELECT item FROM host_questions WHERE resolution IS NULL ORDER BY id"
        ).fetchall()
    )
    return [_question(row) for row in rows]


def open_question_ids(conn: Connection) -> list[int]:
    """The ids of `read_open_questions`, without their contents."""
    rows = object_sequence(
        conn.execute(
            "SELECT id FROM host_questions WHERE resolution IS NULL ORDER BY id"
        ).fetchall()
    )
    return [identifier for (identifier,) in _ID_ROWS.validate_python(rows)]


def last_asked_at(conn: Connection) -> datetime | None:
    """When this Agent last asked the user something, answered since or not."""
    row = object_of(
        conn.execute("SELECT item FROM host_questions ORDER BY id DESC LIMIT 1").fetchone
    )
    return None if row is None else _question(row).created_at


def has_open_question(conn: Connection) -> bool:
    """Whether a question of this Agent still waits for the user."""
    row = object_of(
        conn.execute(
            "SELECT EXISTS(SELECT 1 FROM host_questions WHERE resolution IS NULL)"
        ).fetchone
    )
    return row == (1,)


def _question(row: object) -> PendingQuestion:
    return PendingQuestion.model_validate_json(_text_column(row))


def _text_column(row: object) -> str:
    match row:
        case (str() as value,):
            return value
        case _:
            raise ValueError("Invalid persisted Host question")
