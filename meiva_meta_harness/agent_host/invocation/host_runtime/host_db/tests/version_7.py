"""The Agent registry of `host.db` (version 7), with its projection columns."""

import sqlite3

# Copied from that release's DDL.
_REGISTRY = """
DROP INDEX idx_host_agent_registry_kind;
ALTER TABLE host_agent_registry RENAME TO current_registry;
CREATE TABLE host_agent_registry (
    agent_uuid TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('configured', 'managed', 'route')),
    status TEXT NOT NULL CHECK (status IN ('active', 'inactive', 'remote')),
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
INSERT INTO host_agent_registry (
    agent_uuid, kind, status, display_to_user, entry_json, position, created_at, updated_at,
    host_node
)
SELECT agent_uuid, kind, status, 1, entry_json, position, '', '', host_node
FROM current_registry;
DROP TABLE current_registry;
CREATE INDEX idx_host_agent_registry_kind ON host_agent_registry(kind, position);
"""


def restore_registry_columns(conn: sqlite3.Connection) -> None:
    """Give a current host.db the registry table that release wrote."""
    _ = conn.executescript(_REGISTRY)
