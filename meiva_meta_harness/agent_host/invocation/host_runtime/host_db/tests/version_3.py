"""A host.db as the release before self-claimed sessions left it."""

import sqlite3
from contextlib import closing
from pathlib import Path

# The bridge tables of host.db version 3, before a session could claim its own identity.
V3_BRIDGE_TABLES = """
CREATE TABLE bridge_clients (
    client_id TEXT PRIMARY KEY,
    agent_uuid TEXT NOT NULL,
    model_token_digest TEXT NOT NULL UNIQUE,
    daemon_token_digest TEXT NOT NULL UNIQUE,
    CHECK (model_token_digest <> daemon_token_digest)
) STRICT;
CREATE TABLE bridge_claim_grants (
    grant_digest TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES bridge_clients(client_id),
    agent_uuid TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    pairing_verifier BLOB NOT NULL CHECK (length(pairing_verifier) = 32),
    expires_at REAL NOT NULL
) STRICT;
CREATE TABLE bridge_bindings (
    binding_id TEXT PRIMARY KEY CHECK (length(binding_id) = 32),
    client_id TEXT NOT NULL REFERENCES bridge_clients(client_id),
    agent_uuid TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    pairing_verifier BLOB NOT NULL CHECK (length(pairing_verifier) = 32),
    claim_digest TEXT UNIQUE REFERENCES bridge_claim_grants(grant_digest),
    operation_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending_bridge', 'active', 'revoked')),
    UNIQUE(client_id, operation_key),
    UNIQUE(agent_uuid, generation)
) STRICT;
CREATE UNIQUE INDEX bridge_bindings_current ON bridge_bindings(agent_uuid) WHERE state <> 'revoked';
CREATE UNIQUE INDEX bridge_native_current ON bridge_bindings(provider, native_session_id)
    WHERE state <> 'revoked';
PRAGMA user_version = 3;
"""


def downgrade_to_version_3(host_db: Path) -> None:
    """Turn a current host.db with no bound sessions back into a version 3 one."""
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _ = conn.executescript(
            "DROP TABLE bridge_bindings; DROP TABLE local_mcp_tokens;" + V3_BRIDGE_TABLES
        )
