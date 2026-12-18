from __future__ import annotations

import sqlite3
from typing import Final

from services.agent_runner.agent_host.invocation.host_schedules.store import (
    install_node_schedule_schema,
)

from ..registry_store import ensure_registry_schema

_SCHEMA_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS local_agent_summary (
        agent_id INTEGER PRIMARY KEY,
        agent_uuid TEXT NOT NULL UNIQUE,
        host TEXT NOT NULL,
        name TEXT,
        status TEXT NOT NULL DEFAULT 'idle',
        model TEXT,
        harness TEXT,
        parent_agent_id INTEGER,
        last_message_preview TEXT,
        last_activity_at TEXT,
        unread_count INTEGER NOT NULL DEFAULT 0,
        pending_questions INTEGER NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0,
        meta_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS peer_agent_summary_cache (
        agent_id INTEGER PRIMARY KEY,
        agent_uuid TEXT NOT NULL UNIQUE,
        host TEXT NOT NULL,
        name TEXT,
        status TEXT NOT NULL DEFAULT 'idle',
        model TEXT,
        harness TEXT,
        parent_agent_id INTEGER,
        last_message_preview TEXT,
        last_activity_at TEXT,
        unread_count INTEGER NOT NULL DEFAULT 0,
        pending_questions INTEGER NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0,
        meta_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL,
        synced_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_peer_agent_summary_host ON peer_agent_summary_cache(host)",
    """
    CREATE TABLE IF NOT EXISTS host_sync_outbox (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        entity_key TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_host_sync_outbox_kind_key ON host_sync_outbox(kind, entity_key)",
    """
    CREATE TABLE IF NOT EXISTS peer_sync_cursors (
        peer_host TEXT PRIMARY KEY,
        last_seq INTEGER NOT NULL DEFAULT 0,
        observed_at TEXT,
        reachable INTEGER NOT NULL DEFAULT 0
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS local_usage_hourly (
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
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS peer_usage_hourly_cache (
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
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_peer_usage_hourly_hour ON peer_usage_hourly_cache(hour_utc)",
    """
    CREATE TABLE IF NOT EXISTS local_turn_activity_hourly (
        host TEXT NOT NULL,
        hour_utc TEXT NOT NULL,
        agent_ids_json TEXT NOT NULL DEFAULT '[]',
        started_count INTEGER NOT NULL DEFAULT 0,
        completed_count INTEGER NOT NULL DEFAULT 0,
        failed_count INTEGER NOT NULL DEFAULT 0,
        reconciliation_required_count INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (host, hour_utc)
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS peer_turn_activity_hourly_cache (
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
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_peer_turn_activity_hourly_hour ON peer_turn_activity_hourly_cache(hour_utc)",
    """
    CREATE TABLE IF NOT EXISTS subscription_balances (
        provider TEXT NOT NULL,
        account TEXT NOT NULL,
        source_host TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        expires_at TEXT,
        windows_json TEXT NOT NULL,
        PRIMARY KEY (provider, account)
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS operator_attention_spans (
        span_id TEXT PRIMARY KEY,
        source_host TEXT NOT NULL,
        client_id TEXT NOT NULL,
        agent_id INTEGER,
        started_at TEXT NOT NULL,
        ended_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_operator_attention_started ON operator_attention_spans(started_at)",
    """
    CREATE TABLE IF NOT EXISTS operator_settings (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS mcp_principal_identities (
        principal TEXT PRIMARY KEY,
        agent_uuid TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS mcp_oauth_clients (
        client_id TEXT PRIMARY KEY,
        client_name TEXT NOT NULL,
        redirect_uris_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS mcp_oauth_codes (
        code_hash TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        code_challenge TEXT NOT NULL,
        code_challenge_method TEXT NOT NULL,
        scope TEXT NOT NULL,
        expires_at REAL NOT NULL,
        used INTEGER NOT NULL DEFAULT 0
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS mcp_oauth_tokens (
        token_hash TEXT PRIMARY KEY,
        token_kind TEXT NOT NULL,
        client_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        expires_at REAL NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    ) STRICT
    """,
)


def ensure_host_schema(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA_STATEMENTS:
        _ = conn.execute(statement)
    ensure_registry_schema(conn)
    install_node_schedule_schema(conn)
