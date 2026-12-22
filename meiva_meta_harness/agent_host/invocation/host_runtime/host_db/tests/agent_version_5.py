"""An agent.db as the release with a separate last-activity record left it."""

import sqlite3
from contextlib import closing
from pathlib import Path

_DOWNGRADE = """
DROP TABLE host_open_turn;
DROP INDEX idx_host_projected_turns_activity;
ALTER TABLE host_bridge_status DROP COLUMN background_json;
CREATE TABLE host_directory_activity (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    revision INTEGER NOT NULL CHECK (revision > 0),
    last_active_at TEXT NOT NULL
) STRICT;
CREATE TABLE host_projection_gaps (
    gap_key TEXT PRIMARY KEY CHECK (length(gap_key) = 64),
    harness TEXT NOT NULL,
    session_id TEXT,
    source_ref TEXT NOT NULL CHECK (length(source_ref) > 0),
    detail TEXT NOT NULL CHECK (length(detail) > 0),
    observed_at TEXT NOT NULL
) STRICT;
INSERT INTO host_directory_activity VALUES (1, 1, '2026-12-01T00:00:00+00:00');
PRAGMA user_version = 5;
"""


def downgrade_to_version_5(database: Path) -> None:
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript(_DOWNGRADE)
