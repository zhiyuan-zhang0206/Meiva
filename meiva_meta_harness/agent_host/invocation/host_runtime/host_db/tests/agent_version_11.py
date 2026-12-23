"""`agent.db` (version 11) as the release that kept no inputs of a stopped turn."""

import sqlite3
from contextlib import closing
from pathlib import Path


def downgrade_to_version_11(database: Path) -> None:
    """Turn a current agent.db back into a version 11 one."""
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript("DROP TABLE host_stopped_input; PRAGMA user_version = 11;")
