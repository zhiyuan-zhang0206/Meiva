from __future__ import annotations

import sqlite3
from typing import Final

HOST_SCHEMA_VERSION: Final[int] = 2

_SCHEMA_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS host_agents (
        agent_id INTEGER PRIMARY KEY,
        agent_uuid TEXT NOT NULL UNIQUE,
        host TEXT NOT NULL,
        name TEXT,
        status TEXT NOT NULL DEFAULT 'idle',
        model TEXT,
        harness TEXT,
        parent_agent_id INTEGER,
        workspace_path TEXT,
        config_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        archived INTEGER NOT NULL DEFAULT 0
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_host_agents_host_updated ON host_agents(host, updated_at)",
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
        cost_usd REAL NOT NULL DEFAULT 0.0,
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
        cost_usd REAL NOT NULL DEFAULT 0.0,
        request_count INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        synced_at TEXT NOT NULL,
        PRIMARY KEY (host, hour_utc, provider, model)
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_peer_usage_hourly_hour ON peer_usage_hourly_cache(hour_utc)",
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
    CREATE TABLE IF NOT EXISTS cluster_schedules (
        schedule_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        cron_expr TEXT,
        interval_seconds INTEGER,
        run_at TEXT,
        timezone TEXT NOT NULL DEFAULT 'UTC',
        required_capability TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS cluster_schedule_runs (
        schedule_id TEXT NOT NULL,
        fire_slot TEXT NOT NULL,
        executor_host TEXT NOT NULL,
        status TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        result_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (schedule_id, fire_slot)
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
    CREATE TABLE IF NOT EXISTS external_agents (
        alias INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        client_name TEXT NOT NULL UNIQUE,
        label TEXT NOT NULL,
        harness TEXT NOT NULL,
        connected_host TEXT NOT NULL,
        status TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_external_agents_host ON external_agents(connected_host)",
    """
    CREATE TABLE IF NOT EXISTS external_agent_inbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_uuid TEXT NOT NULL,
        from_principal TEXT NOT NULL,
        from_alias INTEGER,
        content TEXT NOT NULL,
        operation_key TEXT NOT NULL,
        created_at TEXT NOT NULL,
        acked_at TEXT,
        UNIQUE(agent_uuid, operation_key)
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_external_inbox_agent ON external_agent_inbox(agent_uuid, id)",
    """
    CREATE TABLE IF NOT EXISTS external_agent_replies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_uuid TEXT NOT NULL,
        inbox_id INTEGER,
        content TEXT NOT NULL,
        reply_key TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_external_replies_agent ON external_agent_replies(agent_uuid, id)",
    """
    CREATE TABLE IF NOT EXISTS external_event_subscriptions (
        id TEXT PRIMARY KEY,
        agent_uuid TEXT NOT NULL,
        event_types_json TEXT NOT NULL,
        delivery_mode TEXT NOT NULL,
        webhook_url TEXT,
        hmac_secret TEXT,
        created_at TEXT NOT NULL,
        last_cursor INTEGER NOT NULL DEFAULT 0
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


def ensure_host_schema(
    conn: sqlite3.Connection, *, applied_at: str = "1970-01-01T00:00:00Z"
) -> int:
    for statement in _SCHEMA_STATEMENTS:
        _ = conn.execute(statement)
    _ = conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
        (HOST_SCHEMA_VERSION, applied_at),
    )
    return HOST_SCHEMA_VERSION
