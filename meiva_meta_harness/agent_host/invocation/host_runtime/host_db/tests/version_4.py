"""A host.db as the release with several records of one Agent number left it."""

import sqlite3
from contextlib import closing
from pathlib import Path

_V4_TABLES = """
DROP TABLE mcp_agent_contacts;
DROP INDEX idx_host_agent_registry_kind;
ALTER TABLE host_agent_registry RENAME TO current_registry;
CREATE TABLE host_agent_registry (
    agent_uuid TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('configured', 'managed', 'route')),
    status TEXT NOT NULL CHECK (status IN ('active', 'inactive', 'directory', 'remote')),
    parent_uuid TEXT,
    harness TEXT,
    model TEXT,
    reasoning_effort TEXT,
    workspace_path TEXT,
    display_to_user INTEGER NOT NULL CHECK (display_to_user IN (0, 1)),
    entry_json TEXT NOT NULL,
    position INTEGER NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    host_node TEXT
) STRICT;
INSERT INTO host_agent_registry SELECT * FROM current_registry;
DROP TABLE current_registry;
CREATE INDEX idx_host_agent_registry_kind ON host_agent_registry(kind, position);

CREATE TABLE host_remote_agent_numbers (
    agent TEXT PRIMARY KEY,
    alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
) STRICT;

INSERT INTO host_registry_documents (name, body_json, updated_at)
    SELECT 'legacy_aliases', json_group_array(json_object('alias', alias, 'agent', agent)), ''
    FROM host_agent_numbers;
DELETE FROM host_agent_numbers;
PRAGMA user_version = 4;
"""


def downgrade_to_version_4(host_db: Path) -> None:
    """Turn a current host.db back into a version 4 one that holds its numbers as imported ones."""
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _ = conn.executescript(_V4_TABLES)
