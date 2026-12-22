"""The schema owner for `state/host.db`."""

from __future__ import annotations

from sqlite3 import Connection
from typing import Final

from base.db.sqlite.schema import SqliteSchema
from meiva_meta_harness.storage.schemas.shared import AGENT_MESSAGE_OUTBOX_DDL, SCHEDULES_DDL

_LOCAL_TOKENS_DDL: Final[str] = """
CREATE TABLE local_mcp_tokens (
    token_digest TEXT PRIMARY KEY
) STRICT
"""
_BINDINGS_DDL: Final[str] = """
CREATE TABLE bridge_bindings (
    binding_id TEXT PRIMARY KEY CHECK (length(binding_id) = 32),
    agent_uuid TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    state TEXT NOT NULL CHECK (state IN ('active', 'revoked')),
    UNIQUE(agent_uuid, generation)
) STRICT
"""
_BINDING_INDEXES: Final[tuple[str, ...]] = (
    "CREATE UNIQUE INDEX bridge_bindings_current ON bridge_bindings(agent_uuid) "
    "WHERE state <> 'revoked'",
    "CREATE UNIQUE INDEX bridge_native_current ON bridge_bindings(provider, native_session_id) "
    "WHERE state <> 'revoked'",
)
_BRIDGE_DDL: Final[str] = "".join(
    f"{statement.strip()};\n" for statement in (_LOCAL_TOKENS_DDL, _BINDINGS_DDL, *_BINDING_INDEXES)
)


def _self_claimed_bindings(conn: Connection) -> None:
    """Keep every binding and accepted model token; drop per-Agent clients, grants and pairing.

    A binding keeps its ID and generation because the Bridge names its local state by them.
    """
    _ = conn.execute(_LOCAL_TOKENS_DDL)
    _ = conn.execute(
        "INSERT INTO local_mcp_tokens SELECT DISTINCT c.model_token_digest FROM bridge_clients c "
        "JOIN bridge_bindings b ON b.client_id = c.client_id WHERE b.state <> 'revoked'"
    )
    _ = conn.execute("DROP INDEX bridge_bindings_current")
    _ = conn.execute("DROP INDEX bridge_native_current")
    _ = conn.execute("ALTER TABLE bridge_bindings RENAME TO bridge_bindings_v3")
    _ = conn.execute(_BINDINGS_DDL)
    _ = conn.execute(
        "INSERT INTO bridge_bindings SELECT binding_id, agent_uuid, provider, native_session_id, "
        "generation, CASE state WHEN 'revoked' THEN 'revoked' ELSE 'active' END "
        "FROM bridge_bindings_v3"
    )
    for table in ("bridge_bindings_v3", "bridge_claim_grants", "bridge_clients"):
        _ = conn.execute(f"DROP TABLE {table}")
    for index in _BINDING_INDEXES:
        _ = conn.execute(index)


_DDL: Final[str] = f"""
CREATE TABLE subscription_balances (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    source_host TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    expires_at TEXT,
    windows_json TEXT NOT NULL,
    PRIMARY KEY (provider, account)
) STRICT;

CREATE TABLE user_attention_spans (
    span_id TEXT PRIMARY KEY,
    source_host TEXT NOT NULL,
    client_id TEXT NOT NULL,
    agent_id INTEGER,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;
CREATE INDEX idx_user_attention_started ON user_attention_spans(started_at);

CREATE TABLE mcp_oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    redirect_uris_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    agent_uuid TEXT,
    wakeability TEXT NOT NULL DEFAULT 'pull-only' CHECK (wakeability IN ('wakeable', 'pull-only'))
) STRICT;

CREATE TABLE mcp_oauth_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    code_challenge_method TEXT NOT NULL,
    scope TEXT NOT NULL,
    expires_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE mcp_oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    token_kind TEXT NOT NULL,
    client_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    expires_at REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
) STRICT;

{_BRIDGE_DDL}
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
CREATE INDEX idx_host_agent_registry_kind ON host_agent_registry(kind, position);

CREATE TABLE host_registry_documents (
    name TEXT PRIMARY KEY,
    body_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE schedule_runs (
    schedule_id INTEGER NOT NULL,
    nominal_fire_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running', 'succeeded', 'failed', 'interrupted')),
    pgid INTEGER NOT NULL CHECK (pgid > 1),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    CHECK ((state = 'running') = (finished_at IS NULL)),
    PRIMARY KEY (schedule_id, nominal_fire_at)
) STRICT, WITHOUT ROWID;

CREATE TABLE host_agent_number_head (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    namespace TEXT NOT NULL,
    next_ordinal INTEGER NOT NULL CHECK (next_ordinal >= 0)
) STRICT;

CREATE TABLE host_agent_numbers (
    agent TEXT UNIQUE NOT NULL,
    alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
) STRICT;

CREATE TABLE host_remote_agent_numbers (
    agent TEXT PRIMARY KEY,
    alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
) STRICT;

CREATE TABLE mcp_event_subscriptions (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES mcp_oauth_clients(client_id) ON DELETE CASCADE,
    agent_uuid TEXT NOT NULL,
    event_types_json TEXT NOT NULL,
    delivery_mode TEXT NOT NULL,
    webhook_url TEXT,
    hmac_secret TEXT,
    created_at TEXT NOT NULL,
    last_cursor INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    prev_hmac_secret TEXT,
    prev_secret_until TEXT
) STRICT;

CREATE TABLE mcp_inbox_observations (
    client_id TEXT NOT NULL REFERENCES mcp_oauth_clients(client_id) ON DELETE CASCADE,
    agent_uuid TEXT NOT NULL,
    inbox_id INTEGER NOT NULL CHECK (inbox_id > 0),
    webhook_delivered_at TEXT,
    pulled_at TEXT,
    PRIMARY KEY (client_id, agent_uuid, inbox_id)
) STRICT, WITHOUT ROWID;

{SCHEDULES_DDL}
{AGENT_MESSAGE_OUTBOX_DDL}
"""

HOST_DB: Final[SqliteSchema] = SqliteSchema(
    version=4, ddl=_DDL, migrations=((3, 4, _self_claimed_bindings),)
)
