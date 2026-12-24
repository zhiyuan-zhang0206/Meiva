"""What each Agent of a Host runs on, and the change of it that is not over.

A release before version 2 refuses this file. `docs/conventions/runbook.md` (Manual recovery) has the
statements that take it back to version 1.
"""

from sqlite3 import Connection
from typing import Final

from base.db.sqlite.schema import SqliteSchema

_CHANGES: Final = """CREATE TABLE host_runtime_changes (
    agent TEXT PRIMARY KEY,
    change TEXT NOT NULL,
    refused TEXT
) STRICT"""


def _changes_apart(conn: Connection) -> None:
    """A self-restart that waited was kept within the pin. Its letter is written already."""
    _ = conn.execute(_CHANGES)
    waits = "CASE WHEN json_valid(pin) THEN json_type(pin, '$.restart') END = 'object'"
    _ = conn.execute(
        f"""
        INSERT INTO host_runtime_changes (agent, change)
        SELECT agent, json_object(
            'revision', pin ->> '$.restart.transition.decided_at',
            'target', json(pin -> '$.restart.target'),
            'transition', json(pin -> '$.restart.transition'),
            'handing_over', json('true')
        )
        FROM host_runtime_overrides WHERE {waits}
        """  # noqa: S608
    )
    _ = conn.execute(
        f"UPDATE host_runtime_overrides SET pin = pin ->> '$.pin' WHERE {waits}"  # noqa: S608
    )


RUNTIME_OVERRIDES_DB: Final[SqliteSchema] = SqliteSchema(
    version=2,
    ddl=f"""
CREATE TABLE host_runtime_overrides (
    agent TEXT PRIMARY KEY,
    pin TEXT,
    switched INTEGER NOT NULL CHECK (switched IN (0, 1))
) STRICT;

{_CHANGES};
""",
    migrations=((1, 2, _changes_apart),),
)
