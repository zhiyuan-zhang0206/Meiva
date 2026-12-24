"""Target schema for the changes of runtime settings that wait for the end of a turn.

A file of its own: a Host on a release that knows nothing of waiting changes does not read it, and
starts with the settings the Agents have.
"""

from typing import Final

from base.db.sqlite.schema import SqliteSchema

RUNTIME_CHANGES_DB: Final[SqliteSchema] = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE host_runtime_changes (
    agent TEXT PRIMARY KEY,
    change TEXT NOT NULL,
    replaces TEXT
) STRICT;
""",
)
