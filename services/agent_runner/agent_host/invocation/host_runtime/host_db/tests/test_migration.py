from __future__ import annotations

import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_boot import (
    HOST_DB_BUSY_TIMEOUT_MS,
    migrate_node_db_to_host_db,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.schema import (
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
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute(
            "CREATE TABLE owner_agent_numbers (agent_id INTEGER PRIMARY KEY, agent_uuid TEXT NOT NULL)"
        )
        _ = conn.execute(
            "CREATE TABLE membership_log (seq INTEGER PRIMARY KEY, node TEXT NOT NULL)"
        )
        # domain-owner-ok: sqlite migration from legacy owner schema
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
        assert {"host_agent_numbers", "membership_log"}.issubset(tables)
        # domain-owner-ok: sqlite migration from legacy owner schema
        assert "owner_agent_numbers" not in tables
        assert conn.execute("SELECT agent_id, agent_uuid FROM host_agent_numbers").fetchall() == [
            (405, "uuid-405")
        ]
        assert conn.execute("SELECT seq, node FROM membership_log").fetchall() == [(1, "main-mini")]
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == [
            (HOST_SCHEMA_VERSION,)
        ]
        _ = conn.execute(
            "INSERT INTO host_agent_numbers (agent_id, agent_uuid) VALUES (406, 'uuid-406')"
        )

    assert ensure_host_db(state_dir, applied_at="2026-12-15T02:00:00Z") == host_db

    with host_db_connection(host_db, read_only=True) as conn:
        assert conn.execute(
            "SELECT agent_id FROM host_agent_numbers ORDER BY agent_id"
        ).fetchall() == [(405,), (406,)]

    with closing(sqlite3.connect(legacy_db)) as legacy_conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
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


def _col_names(conn: sqlite3.Connection, table: str) -> set[str]:
    cols: set[str] = set()
    for row in object_sequence(
        conn.execute("SELECT name FROM pragma_table_info(?)", (table,)).fetchall()
    ):
        match row:
            case (str() as col_name,):
                cols.add(col_name)
            case _:
                raise AssertionError(f"unexpected PRAGMA row: {row!r}")
    return cols


def _seed_v9_host_db(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        _ = conn.execute("PRAGMA journal_mode=WAL")
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.executescript(
            """
            CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL) STRICT;
            INSERT INTO schema_migrations (version, applied_at) VALUES (9, '2026-12-15T00:00:00Z');
            CREATE TABLE owner_agent_number_head (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                namespace TEXT NOT NULL,
                next_ordinal INTEGER NOT NULL CHECK (next_ordinal >= 0)
            ) STRICT;
            CREATE TABLE owner_agent_numbers (
                operation_digest TEXT PRIMARY KEY,
                intent_digest TEXT NOT NULL,
                agent TEXT UNIQUE NOT NULL,
                alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
            ) STRICT;
            CREATE TABLE owner_remote_agent_numbers (
                agent TEXT PRIMARY KEY,
                alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
            ) STRICT;
            CREATE TABLE schedule_occurrences (
                schedule_id TEXT NOT NULL,
                nominal_fire_at TEXT NOT NULL,
                state TEXT NOT NULL,
                owner_generation INTEGER NOT NULL CHECK (owner_generation >= 0),
                PRIMARY KEY (schedule_id, nominal_fire_at)
            ) STRICT, WITHOUT ROWID;
            CREATE TABLE schedule_wake_intents (
                schedule_id TEXT NOT NULL,
                nominal_fire_at TEXT NOT NULL,
                owner_generation INTEGER NOT NULL CHECK (owner_generation >= 0),
                approval_digest TEXT NOT NULL,
                PRIMARY KEY (schedule_id, nominal_fire_at)
            ) STRICT, WITHOUT ROWID;
            INSERT INTO owner_agent_number_head (singleton, namespace, next_ordinal) VALUES (1, 'ns-1', 2);
            INSERT INTO owner_agent_numbers (operation_digest, intent_digest, agent, alias)
            VALUES ('op-1', 'in-1', '0190a000-0000-7000-8000-000000000001', 405);
            INSERT INTO owner_remote_agent_numbers (agent, alias)
            VALUES ('0190a000-0000-7000-8000-000000000002', 406);
            INSERT INTO schedule_occurrences (schedule_id, nominal_fire_at, state, owner_generation)
            VALUES ('1', '2026-12-15T12:00:00Z', 'claimed', 0);
            INSERT INTO schedule_wake_intents (schedule_id, nominal_fire_at, owner_generation, approval_digest)
            VALUES ('1', '2026-12-15T12:00:00Z', 0, 'digest-1');
            """
        )
        conn.commit()


def test_v9_to_v10_migrates_owner_number_tables_and_schedule_generations(tmp_path: Path) -> None:
    state_dir = tmp_path / "v9_state"
    state_dir.mkdir()
    db_path = state_dir / "host.db"
    _seed_v9_host_db(db_path)

    assert HOST_SCHEMA_VERSION == 12
    _ = ensure_host_db(state_dir, applied_at="2026-12-15T12:00:00Z")
    _ = ensure_host_db(state_dir, applied_at="2026-12-15T12:05:00Z")

    with host_db_connection(db_path, read_only=True) as conn:
        tables = _table_names(conn)
        # domain-owner-ok: sqlite migration from legacy owner schema
        legacy_tables = {
            "owner_agent_number_head",
            "owner_agent_numbers",
            "owner_remote_agent_numbers",
        }
        assert legacy_tables.isdisjoint(tables)
        assert {
            "host_agent_number_head",
            "host_agent_numbers",
            "host_remote_agent_numbers",
        } <= tables
        assert conn.execute(
            "SELECT singleton, namespace, next_ordinal FROM host_agent_number_head"
        ).fetchall() == [(1, "ns-1", 2)]
        assert conn.execute(
            "SELECT operation_digest, intent_digest, agent, alias FROM host_agent_numbers"
        ).fetchall() == [("op-1", "in-1", "0190a000-0000-7000-8000-000000000001", 405)]
        assert conn.execute("SELECT agent, alias FROM host_remote_agent_numbers").fetchall() == [
            ("0190a000-0000-7000-8000-000000000002", 406)
        ]
        for table in ("schedule_occurrences", "schedule_wake_intents"):
            cols = _col_names(conn, table)
            # domain-owner-ok: sqlite migration from legacy owner schema
            assert "owner_generation" not in cols and "host_generation" in cols
        assert conn.execute(
            "SELECT schedule_id, nominal_fire_at, state, host_generation FROM schedule_occurrences"
        ).fetchall() == [("1", "2026-12-15T12:00:00Z", "claimed", 0)]
        assert conn.execute(
            "SELECT schedule_id, nominal_fire_at, host_generation, approval_digest FROM schedule_wake_intents"
        ).fetchall() == [("1", "2026-12-15T12:00:00Z", 0, "digest-1")]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall() == [(9,), (HOST_SCHEMA_VERSION,)]


def test_ensure_host_db_migrates_legacy_schedule_tables_and_triggers(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "legacy_sched_state"
    state_dir.mkdir()
    db_path = state_dir / "host.db"
    _seed_v9_host_db(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.executescript(
            """
            CREATE TABLE owner_schedule_definitions (
                schedule_id INTEGER PRIMARY KEY CHECK (schedule_id > 0),
                definition_json TEXT NOT NULL
            ) STRICT;
            CREATE TABLE owner_schedule_read_scope (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                owner_agent_id INTEGER NOT NULL,
                revision INTEGER NOT NULL CHECK (revision >= 0)
            ) STRICT;
            CREATE TABLE owner_schedule_read_entries (
                schedule_id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL
            ) STRICT;
            CREATE TABLE owner_schedule_read_runtime (
                schedule_id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL
            ) STRICT;
            INSERT INTO owner_schedule_definitions VALUES (9, '{"kind":"cron"}');
            INSERT INTO owner_schedule_read_scope VALUES (1, 405, 1);
            INSERT INTO owner_schedule_read_entries VALUES (9, '{"id":9}');
            INSERT INTO owner_schedule_read_runtime VALUES (9, '{"running":false}');
            """
        )
        for prefix in (
            "owner_schedule_definitions",  # domain-owner-ok: sqlite migration from legacy owner schema
            "schedule_occurrences",
            "owner_schedule_read_entries",  # domain-owner-ok: sqlite migration from legacy owner schema
            "owner_schedule_read_runtime",  # domain-owner-ok: sqlite migration from legacy owner schema
        ):
            for event in ("INSERT", "UPDATE", "DELETE"):
                # domain-owner-ok: sqlite migration from legacy owner schema
                _ = conn.execute(
                    f"""
                    CREATE TRIGGER {prefix}_revision_{event.lower()}
                    AFTER {event} ON {prefix}
                    BEGIN
                      UPDATE owner_schedule_read_scope SET revision=revision+1 WHERE singleton=1;
                    END
                    """  # noqa: S608
                )
        conn.commit()

    _ = ensure_host_db(state_dir, applied_at="2026-12-16T01:00:00Z")
    _ = ensure_host_db(state_dir, applied_at="2026-12-16T01:05:00Z")

    with host_db_connection(db_path) as conn:
        tables = _table_names(conn)
        # domain-owner-ok: sqlite migration from legacy owner schema
        assert {
            "owner_schedule_definitions",
            "owner_schedule_read_scope",
            "owner_schedule_read_entries",
            "owner_schedule_read_runtime",
        }.isdisjoint(tables)
        assert {
            "host_schedule_definitions",
            "host_schedule_read_scope",
            "host_schedule_read_entries",
            "host_schedule_read_runtime",
        } <= tables
        scope_cols = _col_names(conn, "host_schedule_read_scope")
        # domain-owner-ok: sqlite migration from legacy owner schema
        assert "owner_agent_id" not in scope_cols and "host_agent_id" in scope_cols
        _ = conn.execute('UPDATE host_schedule_read_entries SET payload = \'{"id":9,"v":2}\'')
        assert conn.execute(
            "SELECT host_agent_id, revision FROM host_schedule_read_scope"
        ).fetchone() == (
            405,
            2,
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
