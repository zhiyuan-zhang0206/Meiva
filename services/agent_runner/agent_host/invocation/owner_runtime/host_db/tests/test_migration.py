from __future__ import annotations

import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.owner_boot import (
    HOST_DB_BUSY_TIMEOUT_MS,
    migrate_node_db_to_host_db,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.schema import (
    HOST_SCHEMA_VERSION,
    ensure_host_schema,
)

EXPECTED_WAVE6_TABLES = frozenset(
    {
        "schema_migrations",
        "host_agents",
        "local_agent_summary",
        "peer_agent_summary_cache",
        "host_sync_outbox",
        "peer_sync_cursors",
        "local_usage_hourly",
        "peer_usage_hourly_cache",
        "subscription_balances",
        "cluster_schedules",
        "cluster_schedule_runs",
        "operator_attention_spans",
        "operator_settings",
    }
)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = object_sequence(
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    )
    names: set[str] = set()
    for row in rows:
        match row:
            case (str() as name,):
                names.add(name)
            case _:
                raise AssertionError(f"unexpected sqlite_master row: {row!r}")
    return names


def _seed_legacy_node_db(legacy_db: Path) -> None:
    with closing(sqlite3.connect(legacy_db)) as conn:
        _ = conn.execute("PRAGMA journal_mode=WAL")
        _ = conn.execute(
            "CREATE TABLE owner_agent_numbers (agent_id INTEGER PRIMARY KEY, agent_uuid TEXT NOT NULL)"
        )
        _ = conn.execute(
            "CREATE TABLE membership_log (seq INTEGER PRIMARY KEY, node TEXT NOT NULL)"
        )
        _ = conn.execute(
            "INSERT INTO owner_agent_numbers (agent_id, agent_uuid) VALUES (405, 'uuid-405')"
        )
        _ = conn.execute("INSERT INTO membership_log (seq, node) VALUES (1, 'main-mini')")
        conn.commit()


def _assert_wal_and_busy_timeout(conn: sqlite3.Connection) -> None:
    match object_of(conn.execute("PRAGMA journal_mode").fetchone):
        case (str() as mode,):
            assert mode.lower() == "wal"
        case other:
            raise AssertionError(f"unexpected journal_mode: {other!r}")
    match object_of(conn.execute("PRAGMA busy_timeout").fetchone):
        case (int() as busy_val,):
            assert busy_val >= HOST_DB_BUSY_TIMEOUT_MS
        case other:
            raise AssertionError(f"unexpected busy_timeout: {other!r}")


def test_node_db_to_host_db_backup_migration_preserves_legacy_tables_and_permissions(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    legacy_db = state_dir / "node.db"
    _seed_legacy_node_db(legacy_db)

    host_db = ensure_host_db(state_dir, applied_at="2026-12-15T01:00:00Z")

    assert host_db == state_dir / "host.db"
    assert host_db.exists() and legacy_db.exists()
    assert stat.S_IMODE(host_db.stat().st_mode) == 0o600

    with host_db_connection(host_db) as conn:
        _assert_wal_and_busy_timeout(conn)
        tables = _table_names(conn)
        assert EXPECTED_WAVE6_TABLES.issubset(tables)
        assert {"owner_agent_numbers", "membership_log"}.issubset(tables)
        assert conn.execute("SELECT agent_id, agent_uuid FROM owner_agent_numbers").fetchall() == [
            (405, "uuid-405")
        ]
        assert conn.execute("SELECT seq, node FROM membership_log").fetchall() == [(1, "main-mini")]
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == [
            (HOST_SCHEMA_VERSION,)
        ]
        _ = conn.execute(
            "INSERT INTO owner_agent_numbers (agent_id, agent_uuid) VALUES (406, 'uuid-406')"
        )

    assert ensure_host_db(state_dir, applied_at="2026-12-15T02:00:00Z") == host_db

    with host_db_connection(host_db, read_only=True) as conn:
        assert conn.execute(
            "SELECT agent_id FROM owner_agent_numbers ORDER BY agent_id"
        ).fetchall() == [(405,), (406,)]

    with closing(sqlite3.connect(legacy_db)) as legacy_conn:
        assert legacy_conn.execute("SELECT agent_id FROM owner_agent_numbers").fetchall() == [
            (405,)
        ]
        assert "host_sync_outbox" not in _table_names(legacy_conn)


def test_fresh_host_db_without_node_db_sets_permissions_and_wal(tmp_path: Path) -> None:
    state_dir = tmp_path / "fresh_state"
    host_db = migrate_node_db_to_host_db(state_dir)

    assert host_db == state_dir / "host.db"
    assert host_db.exists()
    assert not (state_dir / "node.db").exists()
    assert stat.S_IMODE(host_db.stat().st_mode) == 0o600

    with host_db_connection(host_db) as conn:
        _assert_wal_and_busy_timeout(conn)


def test_ensure_host_schema_migrates_subscription_rotation_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_host.db"
    with closing(sqlite3.connect(db_path)) as conn:
        _ = conn.execute(
            """
            CREATE TABLE external_event_subscriptions (
                id TEXT PRIMARY KEY,
                agent_uuid TEXT NOT NULL,
                event_types_json TEXT NOT NULL,
                delivery_mode TEXT NOT NULL,
                webhook_url TEXT,
                hmac_secret TEXT,
                created_at TEXT NOT NULL,
                last_cursor INTEGER NOT NULL DEFAULT 0
            ) STRICT
            """
        )
        _ = ensure_host_schema(conn, applied_at="2026-12-15T01:00:00Z")
        cols: set[str] = set()
        for row in object_sequence(
            conn.execute(
                "SELECT name FROM pragma_table_info('external_event_subscriptions')"
            ).fetchall()
        ):
            match row:
                case (str() as col_name,):
                    cols.add(col_name)
                case _:
                    raise AssertionError(f"unexpected PRAGMA row: {row!r}")
        assert {"expires_at", "prev_hmac_secret", "prev_secret_until"} <= cols
