"""Exact private database schema for one Bridge binding generation."""

from sqlite3 import Connection
from typing import Final

from base.db.sqlite.schema import SqliteSchema


def _add_usage_offset(conn: Connection) -> None:
    _ = conn.execute("ALTER TABLE checkpoint ADD COLUMN usage_offset INTEGER NOT NULL DEFAULT 0")


BRIDGE_DB: Final[SqliteSchema] = SqliteSchema(
    version=2,
    ddl="""
CREATE TABLE checkpoint (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    offset INTEGER NOT NULL,
    file_id TEXT NOT NULL,
    anchor TEXT NOT NULL,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    usage_offset INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE event_outbox (
    seq INTEGER PRIMARY KEY,
    event_json TEXT NOT NULL
) STRICT;

CREATE TABLE attempts (
    operation_id TEXT PRIMARY KEY,
    native_key TEXT NOT NULL UNIQUE,
    admitted INTEGER NOT NULL CHECK (admitted IN (0, 1)),
    acked INTEGER NOT NULL DEFAULT 0 CHECK (acked IN (0, 1)),
    in_context INTEGER NOT NULL DEFAULT 0 CHECK (in_context IN (0, 1))
) STRICT;
""",
    migrations=((1, 2, _add_usage_offset),),
)


CODEX_BRIDGE_DB: Final[SqliteSchema] = SqliteSchema(
    version=2,
    ddl=BRIDGE_DB.ddl
    + """
CREATE TABLE codex_inputs (
    operation_id TEXT PRIMARY KEY,
    native_key TEXT NOT NULL UNIQUE,
    expected_turn TEXT,
    admitted_turn TEXT,
    context_item TEXT,
    rejected INTEGER NOT NULL DEFAULT 0 CHECK (rejected IN (0, 1))
) STRICT;

CREATE TABLE codex_turns (
    turn_id TEXT PRIMARY KEY,
    projection TEXT NOT NULL
) STRICT;
""",
    migrations=((1, 2, _add_usage_offset),),
)
