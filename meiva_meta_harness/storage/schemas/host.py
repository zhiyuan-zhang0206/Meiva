"""The schema owner for `state/host.db`."""

from __future__ import annotations

from typing import Final

from base.db.sqlite.schema import SqliteSchema
from meiva_meta_harness.storage.schemas.shared import AGENT_MESSAGE_OUTBOX_DDL, SCHEDULES_DDL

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

HOST_DB: Final[SqliteSchema] = SqliteSchema(version=3, ddl=_DDL)
