"""`agent.db` (version 12) as the release whose Agent databases also said where the Agent was and
who ran it."""

import sqlite3
from contextlib import closing
from pathlib import Path

from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_13 import (
    downgrade_to_version_13,
)

_DOWNGRADE = """
CREATE TABLE host_bridge_home (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1)
) STRICT;
CREATE TABLE host_record_free_client (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1)
) STRICT;
CREATE TABLE host_authority (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    cluster_id TEXT NOT NULL,
    agent TEXT NOT NULL
) STRICT;
PRAGMA user_version = 12;
"""


def downgrade_to_version_12(database: Path) -> None:
    """Turn a current agent.db back into a version 12 one."""
    downgrade_to_version_13(database)
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript(_DOWNGRADE)
