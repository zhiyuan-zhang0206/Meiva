"""The schema owner for `state/host.db`."""

from __future__ import annotations

from typing import Final

from base.db.sqlite.schema import SqliteSchema
from base.db.sqlite.schemas.shared import (
    AGENT_MESSAGE_OUTBOX_DDL,
    HOST_INTERRUPT_INTENTS_DDL,
    SCHEDULES_DDL,
)

_DDL: Final[str] = f"""
CREATE TABLE local_agent_summary (
    agent_id INTEGER PRIMARY KEY,
    agent_uuid TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    name TEXT,
    status TEXT,
    model TEXT,
    harness TEXT,
    parent_agent_id INTEGER,
    last_message_preview TEXT,
    last_activity_at TEXT,
    unread_count INTEGER NOT NULL DEFAULT 0,
    pending_questions INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{{}}',
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE peer_agent_summary_cache (
    agent_id INTEGER PRIMARY KEY,
    agent_uuid TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    name TEXT,
    status TEXT,
    model TEXT,
    harness TEXT,
    parent_agent_id INTEGER,
    last_message_preview TEXT,
    last_activity_at TEXT,
    unread_count INTEGER NOT NULL DEFAULT 0,
    pending_questions INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{{}}',
    updated_at TEXT NOT NULL,
    synced_at TEXT NOT NULL
) STRICT;
CREATE INDEX idx_peer_agent_summary_host ON peer_agent_summary_cache(host);

CREATE TABLE host_sync_outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;
CREATE INDEX idx_host_sync_outbox_kind_key ON host_sync_outbox(kind, entity_key);

CREATE TABLE peer_sync_cursors (
    peer_host TEXT PRIMARY KEY,
    last_seq INTEGER NOT NULL DEFAULT 0,
    observed_at TEXT,
    reachable INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE local_usage_hourly (
    host TEXT NOT NULL,
    hour_utc TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cache_metered_input_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    subscription_cost_usd REAL NOT NULL DEFAULT 0.0,
    request_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (host, hour_utc, provider, model)
) STRICT;

CREATE TABLE peer_usage_hourly_cache (
    host TEXT NOT NULL,
    hour_utc TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cache_metered_input_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    subscription_cost_usd REAL NOT NULL DEFAULT 0.0,
    request_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (host, hour_utc, provider, model)
) STRICT;
CREATE INDEX idx_peer_usage_hourly_hour ON peer_usage_hourly_cache(hour_utc);

CREATE TABLE local_turn_activity_hourly (
    host TEXT NOT NULL,
    hour_utc TEXT NOT NULL,
    agent_ids_json TEXT NOT NULL DEFAULT '[]',
    started_count INTEGER NOT NULL DEFAULT 0,
    completed_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    reconciliation_required_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (host, hour_utc)
) STRICT;

CREATE TABLE peer_turn_activity_hourly_cache (
    host TEXT NOT NULL,
    hour_utc TEXT NOT NULL,
    agent_ids_json TEXT NOT NULL DEFAULT '[]',
    started_count INTEGER NOT NULL DEFAULT 0,
    completed_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    reconciliation_required_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (host, hour_utc)
) STRICT;
CREATE INDEX idx_peer_turn_activity_hourly_hour ON peer_turn_activity_hourly_cache(hour_utc);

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
    created_at TEXT NOT NULL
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

{SCHEDULES_DDL}
{AGENT_MESSAGE_OUTBOX_DDL}
{HOST_INTERRUPT_INTENTS_DDL}
"""

HOST_DB: Final[SqliteSchema] = SqliteSchema(version=1, ddl=_DDL)
