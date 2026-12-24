"""`agent.db` (version 13) as the release that did not keep what its timeline could not show."""

import sqlite3
from contextlib import closing
from pathlib import Path

_DOWNGRADE = """
DROP TABLE host_timeline_backlog;
PRAGMA user_version = 13;
"""


def downgrade_to_version_13(database: Path) -> None:
    """Turn a current agent.db back into a version 13 one."""
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript(_DOWNGRADE)
