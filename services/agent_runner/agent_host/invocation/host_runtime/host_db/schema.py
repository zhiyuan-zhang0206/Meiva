from __future__ import annotations

import sqlite3
from typing import Final, TypeGuard

from base.db.sqlite.agent_migration import migrate_host_db_legacy_owner_schema
from base.host.boundary.untyped import object_sequence

from ..registry_store import ensure_registry_schema

HOST_SCHEMA_VERSION: Final[int] = 13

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
        uuid TEXT PRIMARY KEY,
        alias INTEGER NOT NULL,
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
    "CREATE INDEX IF NOT EXISTS idx_external_agents_alias ON external_agents(alias)",
    """
    CREATE TABLE IF NOT EXISTS mcp_principal_identities (
        principal TEXT PRIMARY KEY,
        agent_uuid TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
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
        quote_json TEXT,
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
        created_at TEXT NOT NULL,
        suggestions_json TEXT NOT NULL DEFAULT '[]',
        read_at TEXT
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_external_replies_agent ON external_agent_replies(agent_uuid, id)",
    """
    CREATE TABLE IF NOT EXISTS external_agent_questions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_uuid TEXT NOT NULL,
        title TEXT NOT NULL,
        content TEXT,
        question_json TEXT NOT NULL,
        resolution TEXT CHECK (resolution IN ('answered', 'skipped', 'withdrawn')),
        answer_json TEXT,
        created_at TEXT NOT NULL,
        resolved_at TEXT
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_external_questions_agent ON external_agent_questions(agent_uuid, id)",
    """
    CREATE TABLE IF NOT EXISTS external_question_operations (
        agent_uuid TEXT NOT NULL,
        action TEXT NOT NULL,
        operation_key TEXT NOT NULL,
        digest TEXT NOT NULL,
        result_json TEXT NOT NULL,
        PRIMARY KEY (agent_uuid, action, operation_key)
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS external_event_subscriptions (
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
    """
    CREATE TABLE IF NOT EXISTS external_schedules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        description TEXT,
        trigger_kind TEXT NOT NULL CHECK (trigger_kind IN ('at', 'cron', 'every')),
        target_agent_uuid TEXT NOT NULL,
        target_alias INTEGER,
        creator_agent_uuid TEXT,
        creator_alias INTEGER,
        message TEXT NOT NULL,
        run_at TEXT,
        cron_expr TEXT,
        interval_seconds INTEGER,
        timezone TEXT NOT NULL,
        timeout_seconds INTEGER NOT NULL,
        next_launch_at TEXT,
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        status TEXT NOT NULL,
        last_error TEXT,
        machine TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_external_schedules_due ON external_schedules(enabled, status, next_launch_at)",
    """
    CREATE TABLE IF NOT EXISTS external_agent_work_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_uuid TEXT NOT NULL,
        turn_key TEXT NOT NULL,
        inbox_id INTEGER,
        display_id INTEGER,
        item_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('agent_reasoning', 'agent_code', 'code_output')),
        payload TEXT NOT NULL,
        source TEXT,
        created_at TEXT,
        started_at TEXT,
        ended_at TEXT,
        activity_pending INTEGER CHECK (activity_pending IN (0, 1)),
        updated_at TEXT NOT NULL,
        UNIQUE(agent_uuid, turn_key, item_id)
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_external_work_steps_agent ON external_agent_work_steps(agent_uuid, id)",
    """
    CREATE TABLE IF NOT EXISTS external_chat_view (
        agent_uuid TEXT PRIMARY KEY,
        hidden INTEGER NOT NULL DEFAULT 0 CHECK (hidden IN (0, 1)),
        seen_id INTEGER NOT NULL DEFAULT 0 CHECK (seen_id >= 0),
        manual_unread_revision INTEGER CHECK (
            manual_unread_revision IS NULL OR manual_unread_revision > 0
        ),
        next_revision INTEGER NOT NULL DEFAULT 1 CHECK (next_revision >= 1),
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS external_chat_view_ops (
        agent_uuid TEXT NOT NULL,
        operation_key TEXT NOT NULL,
        command_json TEXT NOT NULL,
        response_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (agent_uuid, operation_key)
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS external_agent_steps (
        agent_uuid TEXT PRIMARY KEY,
        steps_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
)


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = object_sequence(conn.execute(f"PRAGMA table_info({table_name})").fetchall())
    columns: set[str] = set()
    for row in rows:
        if _is_row_tuple(row) and len(row) >= 2 and isinstance(row[1], str):
            columns.add(row[1])
    return columns


def _table_pk_columns(conn: sqlite3.Connection, table_name: str) -> dict[str, int]:
    rows = object_sequence(conn.execute(f"PRAGMA table_info({table_name})").fetchall())
    pks: dict[str, int] = {}
    for row in rows:
        if (
            _is_row_tuple(row)
            and len(row) >= 6
            and isinstance(row[1], str)
            and isinstance(row[5], int)
            and not isinstance(row[5], bool)
        ):
            pks[row[1]] = row[5]
    return pks


def _migrate_external_agents_v5_to_v6(conn: sqlite3.Connection) -> None:
    _ = conn.execute("DROP TABLE IF EXISTS external_agents_v6")
    _ = conn.execute(
        """
        CREATE TABLE external_agents_v6 (
            uuid TEXT PRIMARY KEY,
            alias INTEGER NOT NULL,
            client_name TEXT NOT NULL UNIQUE,
            label TEXT NOT NULL,
            harness TEXT NOT NULL,
            connected_host TEXT NOT NULL,
            status TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        ) STRICT
        """
    )
    _ = conn.execute(
        """
        INSERT INTO external_agents_v6 (
            uuid, alias, client_name, label, harness, connected_host,
            status, last_seen_at, created_at, metadata_json
        )
        SELECT
            uuid, alias, client_name, label, harness, connected_host,
            status, last_seen_at, created_at, metadata_json
        FROM external_agents
        """
    )
    _ = conn.execute("DROP TABLE external_agents")
    _ = conn.execute("ALTER TABLE external_agents_v6 RENAME TO external_agents")
    _ = conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_external_agents_host ON external_agents(connected_host)"
    )
    _ = conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_external_agents_alias ON external_agents(alias)"
    )


def _migrate_external_schedules_v7_to_v8(conn: sqlite3.Connection) -> None:
    sched_cols = _table_columns(conn, "external_schedules")
    if "owner_agent_uuid" in sched_cols and "creator_agent_uuid" not in sched_cols:
        _ = conn.execute(
            "ALTER TABLE external_schedules RENAME COLUMN owner_agent_uuid TO creator_agent_uuid"
        )
    elif "creator_agent_uuid" not in sched_cols:
        _ = conn.execute("ALTER TABLE external_schedules ADD COLUMN creator_agent_uuid TEXT")
    if "owner_alias" in sched_cols and "creator_alias" not in sched_cols:
        _ = conn.execute(
            "ALTER TABLE external_schedules RENAME COLUMN owner_alias TO creator_alias"
        )
    elif "creator_alias" not in sched_cols:
        _ = conn.execute("ALTER TABLE external_schedules ADD COLUMN creator_alias INTEGER")


def ensure_host_schema(
    conn: sqlite3.Connection, *, applied_at: str = "1970-01-01T00:00:00Z"
) -> int:
    for statement in _SCHEMA_STATEMENTS:
        _ = conn.execute(statement)
    ensure_registry_schema(conn)
    ext_pks = _table_pk_columns(conn, "external_agents")
    if ext_pks.get("alias") == 1 or ext_pks.get("uuid") == 0:
        _migrate_external_agents_v5_to_v6(conn)
    _migrate_external_schedules_v7_to_v8(conn)
    _ = migrate_host_db_legacy_owner_schema(conn)
    inbox_cols = _table_columns(conn, "external_agent_inbox")
    if "quote_json" not in inbox_cols:
        _ = conn.execute("ALTER TABLE external_agent_inbox ADD COLUMN quote_json TEXT")
    reply_cols = _table_columns(conn, "external_agent_replies")
    if "suggestions_json" not in reply_cols:
        _ = conn.execute(
            "ALTER TABLE external_agent_replies "
            "ADD COLUMN suggestions_json TEXT NOT NULL DEFAULT '[]'"
        )
    if "read_at" not in reply_cols:
        _ = conn.execute("ALTER TABLE external_agent_replies ADD COLUMN read_at TEXT")
    sub_cols = _table_columns(conn, "external_event_subscriptions")
    for col_name in ("expires_at", "prev_hmac_secret", "prev_secret_until"):
        if col_name not in sub_cols:
            _ = conn.execute(f"ALTER TABLE external_event_subscriptions ADD COLUMN {col_name} TEXT")
    for usage_table in ("local_usage_hourly", "peer_usage_hourly_cache"):
        usage_cols = _table_columns(conn, usage_table)
        if "cache_metered_input_tokens" not in usage_cols:
            _ = conn.execute(
                f"ALTER TABLE {usage_table} "
                "ADD COLUMN cache_metered_input_tokens INTEGER NOT NULL DEFAULT 0"
            )
        if "subscription_cost_usd" not in usage_cols:
            _ = conn.execute(
                f"ALTER TABLE {usage_table} "
                "ADD COLUMN subscription_cost_usd REAL NOT NULL DEFAULT 0.0"
            )
    _ = conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
        (HOST_SCHEMA_VERSION, applied_at),
    )
    return HOST_SCHEMA_VERSION
