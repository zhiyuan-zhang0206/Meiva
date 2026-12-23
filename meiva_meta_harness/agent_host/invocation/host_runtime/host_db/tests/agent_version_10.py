"""`agent.db` (version 10) as the release that recorded only a harness process with its own session."""

import sqlite3
from contextlib import closing
from pathlib import Path

from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_11 import (
    downgrade_to_version_11,
)

_DOWNGRADE = """
DROP TABLE host_harness_process;
CREATE TABLE host_harness_process (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    pid INTEGER NOT NULL CHECK (pid > 1),
    pgid INTEGER NOT NULL CHECK (pgid = pid),
    started_at REAL NOT NULL CHECK (started_at > 0)
) STRICT;
INSERT INTO host_harness_process VALUES (1, 4242, 4242, 1.5);
PRAGMA user_version = 10;
"""


def downgrade_to_version_10(database: Path) -> None:
    """Turn a current agent.db back into a version 10 one with a recorded process."""
    downgrade_to_version_11(database)
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript(_DOWNGRADE)
