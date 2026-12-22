"""An agent.db as the release with a separate last-activity record left it."""

import sqlite3
from contextlib import closing
from pathlib import Path

from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_6 import (
    downgrade_to_version_6,
)

_DOWNGRADE = """
DROP TABLE host_open_turn;
DROP INDEX idx_host_projected_turns_activity;
ALTER TABLE host_bridge_status DROP COLUMN background_json;
CREATE TABLE host_directory_activity (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    revision INTEGER NOT NULL CHECK (revision > 0),
    last_active_at TEXT NOT NULL
) STRICT;
INSERT INTO host_directory_activity VALUES (1, 1, '2026-12-01T00:00:00+00:00');
PRAGMA user_version = 5;
"""


def downgrade_to_version_5(database: Path) -> None:
    """Turn a current agent.db, with its rows, back into a version 5 one."""
    downgrade_to_version_6(database)
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript(_DOWNGRADE)
