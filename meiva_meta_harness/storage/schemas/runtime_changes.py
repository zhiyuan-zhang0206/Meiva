"""Target schema for the changes of runtime settings that wait for the end of a turn.

A file of its own: a Host on a release that knows nothing of waiting changes does not read it, and
starts with the settings the Agents have. No transaction covers both files, so a row says enough to
tell what became of the change: `replaces` and `becomes` are the settings before and after it, the
second written just before those settings are, and `refused` is why it is not made.
"""

from typing import Final

from base.db.sqlite.schema import SqliteSchema

RUNTIME_CHANGES_DB: Final[SqliteSchema] = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE host_runtime_changes (
    agent TEXT PRIMARY KEY,
    change TEXT NOT NULL,
    replaces TEXT NOT NULL,
    becomes TEXT,
    refused TEXT
) STRICT;
""",
)
