"""`agent.db` (version 8) and `host.db` (version 8) as the release with a stored Bridge event log."""

import sqlite3
from contextlib import closing
from pathlib import Path

from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_9 import (
    downgrade_to_version_9,
)

# The changed tables, copied from that release's DDL.
_AGENT_DOWNGRADE = """
ALTER TABLE host_client_inbox_ack RENAME TO current_ack;
CREATE TABLE host_client_inbox_ack (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id),
    binding_id TEXT CHECK (binding_id IS NULL OR length(binding_id) = 32),
    generation INTEGER CHECK (generation IS NULL OR (binding_id IS NOT NULL AND generation > 0)),
    operation_id TEXT CHECK (operation_id IS NULL OR operation_id <> ''),
    provider TEXT CHECK (provider <> ''),
    native_key TEXT CHECK (length(native_key) BETWEEN 1 AND 256),
    CHECK ((provider IS NULL) = (native_key IS NULL)),
    UNIQUE (provider, native_key)
) STRICT;
INSERT INTO host_client_inbox_ack
    SELECT inbox_id, binding_id, iif(binding_id IS NULL, NULL, 1), operation_id, provider,
        native_key
    FROM current_ack;
DROP TABLE current_ack;
CREATE TABLE host_bridge_inbox_offer (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    inbox_id INTEGER NOT NULL REFERENCES host_inbox(id),
    content TEXT NOT NULL,
    PRIMARY KEY (binding_id, generation, inbox_id)
) STRICT, WITHOUT ROWID;
CREATE TABLE host_bridge_event (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    seq INTEGER NOT NULL CHECK (seq > 0),
    event_id TEXT NOT NULL,
    digest BLOB NOT NULL CHECK (length(digest) = 32),
    arp_event TEXT CHECK (arp_event IS NULL OR json_valid(arp_event)),
    PRIMARY KEY (binding_id, generation, seq),
    UNIQUE (binding_id, generation, event_id)
) STRICT, WITHOUT ROWID;
DROP TABLE host_bridge_status;
CREATE TABLE host_bridge_status (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    status TEXT NOT NULL CHECK (status IN ('running', 'idle', 'unavailable')),
    background_json TEXT CHECK (background_json IS NULL OR json_valid(background_json)),
    PRIMARY KEY (binding_id, generation)
) STRICT, WITHOUT ROWID;
PRAGMA user_version = 8;
"""

_HOST_DOWNGRADE = """
CREATE TABLE local_mcp_tokens (
    token_digest TEXT PRIMARY KEY
) STRICT;
ALTER TABLE bridge_bindings RENAME TO current_bindings;
DROP INDEX bridge_bindings_current;
DROP INDEX bridge_native_current;
CREATE TABLE bridge_bindings (
    binding_id TEXT PRIMARY KEY CHECK (length(binding_id) = 32),
    agent_uuid TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    state TEXT NOT NULL CHECK (state IN ('active', 'revoked')),
    UNIQUE(agent_uuid, generation)
) STRICT;
CREATE UNIQUE INDEX bridge_bindings_current ON bridge_bindings(agent_uuid)
    WHERE state <> 'revoked';
CREATE UNIQUE INDEX bridge_native_current ON bridge_bindings(provider, native_session_id)
    WHERE state <> 'revoked';
INSERT INTO bridge_bindings
    SELECT binding_id, agent_uuid, provider, native_session_id,
        row_number() OVER (PARTITION BY agent_uuid ORDER BY binding_id), state
    FROM current_bindings;
DROP TABLE current_bindings;
PRAGMA user_version = 8;
"""

# The Agent numbers every release before the fleet aliases kept.
_V8_NUMBERS = """
CREATE TABLE host_agent_number_head (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    namespace TEXT NOT NULL,
    next_ordinal INTEGER NOT NULL CHECK (next_ordinal >= 0)
) STRICT;
CREATE TABLE host_agent_numbers (
    agent TEXT UNIQUE NOT NULL,
    alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
) STRICT;
INSERT INTO host_agent_numbers (agent, alias) SELECT agent_uuid, alias FROM fleet_aliases
    WHERE claim IS NULL;
DROP TABLE fleet_aliases;
"""


def downgrade_to_version_8(database: Path) -> None:
    """Turn a current agent.db, with its delivery receipts, back into a version 8 one."""
    downgrade_to_version_9(database)
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript(_AGENT_DOWNGRADE)


def downgrade_host_to_version_8(database: Path) -> None:
    """Turn a current host.db, with its bindings, back into a version 8 one."""
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript(_V8_NUMBERS + _HOST_DOWNGRADE)
