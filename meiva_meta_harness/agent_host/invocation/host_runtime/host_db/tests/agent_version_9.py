"""`agent.db` (version 9) as the release whose turn in progress did not name its inputs."""

import sqlite3
from contextlib import closing
from pathlib import Path

_DOWNGRADE = """
ALTER TABLE host_open_turn DROP COLUMN stopped_at;
ALTER TABLE host_open_turn DROP COLUMN stop_cause;
ALTER TABLE host_open_turn DROP COLUMN inbox_ids;
PRAGMA user_version = 9;
"""


def downgrade_to_version_9(database: Path) -> None:
    """Turn a current agent.db back into a version 9 one."""
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript(_DOWNGRADE)
