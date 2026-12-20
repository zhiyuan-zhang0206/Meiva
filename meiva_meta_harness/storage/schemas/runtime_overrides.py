"""Target schema for the runtime overrides SQLite database."""

from typing import Final

from base.db.sqlite.schema import SqliteSchema

RUNTIME_OVERRIDES_DB: Final[SqliteSchema] = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE host_runtime_overrides (
    agent TEXT PRIMARY KEY,
    pin TEXT,
    switched INTEGER NOT NULL CHECK (switched IN (0, 1))
) STRICT;
""",
)
