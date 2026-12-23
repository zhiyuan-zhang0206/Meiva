"""`agent.db` (version 11) as the release that kept no inputs of a stopped turn."""

import sqlite3
from contextlib import closing
from pathlib import Path

from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_12 import (
    downgrade_to_version_12,
)


def downgrade_to_version_11(database: Path) -> None:
    """Turn a current agent.db back into a version 11 one."""
    downgrade_to_version_12(database)
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript("DROP TABLE host_stopped_input; PRAGMA user_version = 11;")
