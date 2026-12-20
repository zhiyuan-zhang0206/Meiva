"""Target schema for the shells SQLite database."""

from typing import Final

from base.db.sqlite.schema import SqliteSchema

SHELLS_DB: Final[SqliteSchema] = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE agent_shell_counters (
    agent_uuid TEXT PRIMARY KEY,
    next_session_index INTEGER NOT NULL CHECK (next_session_index >= 0)
) STRICT, WITHOUT ROWID;

CREATE TABLE agent_shells (
    agent_uuid TEXT NOT NULL,
    session_id INTEGER NOT NULL CHECK (session_id >= 0),
    pty_name TEXT NOT NULL,
    label TEXT,
    cwd TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    is_background INTEGER NOT NULL DEFAULT 0 CHECK (is_background IN (0, 1)),
    notify_policy TEXT,
    log_path TEXT,
    completion_token TEXT,
    completed_at TEXT,
    exit_code INTEGER,
    completion_delivered_at TEXT,
    reaped_at TEXT,
    released_at TEXT,
    PRIMARY KEY (agent_uuid, session_id)
) STRICT, WITHOUT ROWID;
""",
)
