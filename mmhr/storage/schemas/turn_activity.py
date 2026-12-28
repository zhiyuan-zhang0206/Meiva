"""The user-send evidence kept in the Host's turn-activity.sqlite3."""

from sqlite3 import Connection
from typing import Final

from base.db.sqlite.schema import SqliteSchema

_DDL: Final[tuple[str, ...]] = (
    """
CREATE TABLE user_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_uuid TEXT NOT NULL,
    sent_at TEXT NOT NULL
) STRICT
""",
    """
CREATE INDEX user_sends_window ON user_sends(sent_at)
""",
)


def _sends_by_uuid(conn: Connection) -> None:
    """Name the Agent of a send by UUID. The recorded sends named a number whose meaning changed
    over time, so nothing in this database can name the Agent and they are dropped."""
    _ = conn.execute("DROP TABLE user_sends")
    for statement in _DDL:
        _ = conn.execute(statement)


USER_SENDS_DB: Final[SqliteSchema] = SqliteSchema(
    version=2,
    ddl=";".join(_DDL) + ";",
    migrations=((1, 2, _sends_by_uuid),),
)
