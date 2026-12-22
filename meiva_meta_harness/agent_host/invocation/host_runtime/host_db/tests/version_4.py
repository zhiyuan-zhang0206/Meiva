"""A host.db as earlier releases left it: version 4 and version 6."""

import sqlite3
from contextlib import closing
from pathlib import Path

from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_8 import (
    downgrade_host_to_version_8,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.version_7 import (
    restore_registry_columns,
)

# The queue of unsent messages every earlier release kept, in host.db and in each agent.db.
OUTBOX_DDL = """
CREATE TABLE agent_message_outbox (
    queue_id INTEGER PRIMARY KEY,
    operation_key TEXT NOT NULL UNIQUE,
    target TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload_json TEXT,
    delivery TEXT CHECK (delivery IN ('steer', 'queue')),
    digest TEXT NOT NULL,
    last_attempt INTEGER NOT NULL DEFAULT 0,
    inbox_id INTEGER CHECK (inbox_id > 0),
    ack_digest TEXT,
    CHECK ((inbox_id IS NULL) = (ack_digest IS NULL))
) STRICT;
CREATE INDEX agent_message_outbox_pending
    ON agent_message_outbox (last_attempt, queue_id) WHERE inbox_id IS NULL;
"""

_INBOX_OBSERVATIONS = """
CREATE TABLE mcp_inbox_observations (
    client_id TEXT, agent_uuid TEXT, inbox_id INTEGER, webhook_delivered_at TEXT, pulled_at TEXT
);
"""

_V4_TABLES = """
DROP TABLE mcp_agent_contacts;
CREATE TABLE mcp_inbox_observations (
    client_id TEXT, agent_uuid TEXT, inbox_id INTEGER, webhook_delivered_at TEXT, pulled_at TEXT
);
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


def _before_one_inbox(conn: sqlite3.Connection) -> None:
    """Give a version 8 host.db the registry columns and outbox of the releases before 7."""
    restore_registry_columns(conn)
    _ = conn.executescript(OUTBOX_DDL)


def downgrade_to_version_6(host_db: Path) -> None:
    """Turn a current host.db back into a version 6 one with its own Agent numbers."""
    downgrade_host_to_version_8(host_db)
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _before_one_inbox(conn)
        _ = conn.executescript(_INBOX_OBSERVATIONS + "PRAGMA user_version = 6;")


def downgrade_to_version_4(host_db: Path) -> None:
    """Turn a current host.db back into a version 4 one that holds its numbers as imported ones."""
    downgrade_host_to_version_8(host_db)
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _before_one_inbox(conn)
        _ = conn.executescript(_V4_TABLES)
