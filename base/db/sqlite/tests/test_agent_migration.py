from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from base.db.sqlite.agent_migration import (
    AGENT_HOST_SCHEMA_VERSION,
    agent_db_needs_host_migration,
    ensure_agent_db_migrated,
    migrate_agent_db,
    migrate_host_db_legacy_owner_schema,
)
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_sequence

# domain-owner-ok: sqlite migration from legacy owner schema
_LEGACY_TABLES: tuple[str, ...] = (
    "owner_inbox",
    "owner_inbox_received",
    "owner_inbox_receipts",
    "owner_prior_chat_messages",
    "owner_provider_writer",
    "owner_resume_provider",
    "owner_agent_steps",
    "owner_chat_attachments",
    "owner_authority",
    "owner_schedule_definitions",
    "owner_schedule_read_scope",
    "owner_schedule_read_entries",
    "owner_schedule_read_runtime",
    "owner_agy_background",
    "owner_agy_background_uncertain",
    "owner_native_admissions",
    "owner_native_stops",
    "owner_interrupt_results",
    "owner_turns",
    "owner_turn_work_items",
    "owner_turn_timing",
    "owner_directory_activity",
    "owner_turn_cancel_requests",
    "owner_turn_steering",
    "owner_questions",
    "owner_question_operations",
    "owner_llm_usage_ledger",
    "owner_llm_usage_indexed_turns",
    "owner_interrupt_intents",
)

_HOST_TABLES: tuple[str, ...] = tuple(
    "host_" + name.removeprefix("owner_")
    for name in _LEGACY_TABLES  # domain-owner-ok: sqlite migration from legacy owner schema
)


def _seed_full_legacy_agent_db(db_path: Path) -> None:
    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.executescript(
            """
            CREATE TABLE agent_publications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_key TEXT NOT NULL UNIQUE,
                runtime_source_key BLOB,
                mode TEXT NOT NULL,
                content TEXT,
                suggestions TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            ) STRICT;
            INSERT INTO agent_publications (id, source_key, mode, content, created_at)
            VALUES (10, 'pub-key-1', 'naive', 'hello', '2026-12-15T00:00:00Z');

            CREATE TABLE owner_inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                inbox_operation_id TEXT NOT NULL UNIQUE,
                principal TEXT NOT NULL,
                kind TEXT NOT NULL,
                content TEXT NOT NULL,
                payload_json TEXT
            ) STRICT;
            INSERT INTO owner_inbox (id, inbox_operation_id, principal, kind, content)
            VALUES (1, '1111111111111111111111111111111111111111111111111111111111111111', 'operator:c', 'chat', 'hi'),
                   (2, '2222222222222222222222222222222222222222222222222222222222222222', 'operator:c', 'chat', 'steer');

            CREATE TABLE owner_inbox_received (
                inbox_id INTEGER PRIMARY KEY REFERENCES owner_inbox (id) ON DELETE CASCADE,
                received_at TEXT NOT NULL
            ) STRICT;
            INSERT INTO owner_inbox_received VALUES (1, '2026-12-15T00:00:01Z');

            CREATE TABLE owner_inbox_receipts (
                principal TEXT NOT NULL,
                operation_key TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 0),
                digest TEXT NOT NULL,
                inbox_id INTEGER NOT NULL UNIQUE CHECK (inbox_id > 0),
                inbox_operation_id TEXT NOT NULL UNIQUE,
                PRIMARY KEY (principal, operation_key)
            ) STRICT, WITHOUT ROWID;
            INSERT INTO owner_inbox_receipts VALUES ('operator:c', 'op-1', 0, 'd1', 1, '1111111111111111111111111111111111111111111111111111111111111111');

            CREATE TABLE owner_prior_chat_messages (
                agent TEXT NOT NULL,
                generation INTEGER NOT NULL,
                position INTEGER NOT NULL,
                id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (agent, generation, position)
            ) STRICT, WITHOUT ROWID;
            INSERT INTO owner_prior_chat_messages VALUES ('a1', 0, 1, '0001', 'user', 'prior', '2026-12-15T00:00:00Z');

            CREATE TABLE owner_provider_writer (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                writer TEXT NOT NULL,
                generation INTEGER NOT NULL
            ) STRICT;
            INSERT INTO owner_provider_writer VALUES (1, '0190a000-0000-7000-8000-000000000001', 0);

            CREATE TABLE owner_resume_provider (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                agent_uuid TEXT NOT NULL,
                binding_id TEXT NOT NULL
            ) STRICT;
            INSERT INTO owner_resume_provider VALUES (1, 'a1', 'b1');

            CREATE TABLE owner_agent_steps (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                steps_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            ) STRICT;
            INSERT INTO owner_agent_steps VALUES (1, '[]', '2026-12-15T00:00:00Z');

            CREATE TABLE owner_chat_attachments (
                generation INTEGER NOT NULL,
                id TEXT NOT NULL,
                name TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                received INTEGER NOT NULL,
                data BLOB NOT NULL,
                claimed INTEGER NOT NULL DEFAULT 0,
                UNIQUE (generation, id)
            ) STRICT;
            INSERT INTO owner_chat_attachments VALUES (0, 'att-1', 'f.txt', 'abcd', 3, 3, X'616263', 1);

            CREATE TABLE placement_link (
                generation INTEGER PRIMARY KEY CHECK (generation >= 0),
                digest TEXT NOT NULL,
                owner_node TEXT NOT NULL,
                payload BLOB NOT NULL,
                signature BLOB NOT NULL,
                evidence_digest TEXT NOT NULL
            ) STRICT;
            INSERT INTO placement_link VALUES (0, 'dig-0', 'mini', X'01', X'02', 'ev-0');

            CREATE TABLE owner_authority (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                cluster_id TEXT NOT NULL,
                agent TEXT NOT NULL,
                generation INTEGER REFERENCES placement_link(generation),
                status TEXT
            ) STRICT;
            INSERT INTO owner_authority VALUES (1, 'cluster-1', 'a1', 0, 'active');

            CREATE TABLE owner_schedule_definitions (
                schedule_id INTEGER PRIMARY KEY CHECK (schedule_id > 0),
                definition_json TEXT NOT NULL CHECK (json_valid(definition_json) = 1)
            ) STRICT;
            INSERT INTO owner_schedule_definitions VALUES (7, '{"schedule_id":7}');

            CREATE TABLE schedule_occurrences (
                schedule_id TEXT NOT NULL,
                nominal_fire_at TEXT NOT NULL,
                state TEXT NOT NULL,
                owner_generation INTEGER NOT NULL CHECK (owner_generation >= 0),
                PRIMARY KEY (schedule_id, nominal_fire_at)
            ) STRICT, WITHOUT ROWID;
            INSERT INTO schedule_occurrences VALUES ('7', '2026-12-15T01:00:00Z', 'claimed', 0);

            CREATE TABLE schedule_wake_intents (
                schedule_id TEXT NOT NULL,
                nominal_fire_at TEXT NOT NULL,
                owner_generation INTEGER NOT NULL CHECK(owner_generation >= 0),
                approval_digest TEXT NOT NULL,
                PRIMARY KEY(schedule_id, nominal_fire_at)
            ) STRICT, WITHOUT ROWID;
            INSERT INTO schedule_wake_intents VALUES ('7', '2026-12-15T01:00:00Z', 0, 'app-dig');

            CREATE TABLE owner_schedule_read_scope (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                machine TEXT NOT NULL,
                owner_agent_id INTEGER,
                generation INTEGER NOT NULL CHECK(generation >= 0),
                revision INTEGER NOT NULL CHECK(revision > 0)
            ) STRICT;
            INSERT INTO owner_schedule_read_scope VALUES (1, 'mini', 405, 0, 3);

            CREATE TABLE owner_schedule_read_entries (
                schedule_id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL CHECK(json_valid(payload))
            ) STRICT;
            INSERT INTO owner_schedule_read_entries VALUES (7, '{"id":7}');

            CREATE TABLE owner_schedule_read_runtime (
                schedule_id TEXT NOT NULL,
                nominal_fire_at TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK(generation >= 0),
                admitted_at TEXT NOT NULL,
                finished_at TEXT,
                outcome TEXT,
                PRIMARY KEY(schedule_id, nominal_fire_at, generation)
            ) STRICT, WITHOUT ROWID;
            INSERT INTO owner_schedule_read_runtime VALUES ('7', '2026-12-15T01:00:00Z', 0, '2026-12-15T01:00:00Z', NULL, NULL);

            CREATE TABLE owner_agy_background (
                publication_id INTEGER PRIMARY KEY CHECK (publication_id > 0),
                source_key BLOB NOT NULL UNIQUE,
                generation INTEGER NOT NULL,
                evidence TEXT NOT NULL
            ) STRICT;
            INSERT INTO owner_agy_background VALUES (10, X'0102', 0, '{}');

            CREATE TABLE owner_agy_background_uncertain (
                writer TEXT PRIMARY KEY,
                generation INTEGER NOT NULL,
                unconfirmed INTEGER NOT NULL
            ) STRICT;
            INSERT INTO owner_agy_background_uncertain VALUES ('w-1', 0, 2);

            CREATE TABLE owner_turns (
                inbox_id INTEGER PRIMARY KEY REFERENCES owner_inbox (id),
                inbox_operation_id TEXT NOT NULL UNIQUE,
                receipt_digest TEXT NOT NULL,
                generation INTEGER NOT NULL,
                status TEXT NOT NULL,
                result_json TEXT,
                publication_id INTEGER UNIQUE REFERENCES agent_publications (id),
                publication_key BLOB UNIQUE,
                failure_reason TEXT
            ) STRICT;
            INSERT INTO owner_turns VALUES
                (1, '1111111111111111111111111111111111111111111111111111111111111111', 'd1', 0, 'completed', '{}', 10, X'0011', NULL),
                (2, '2222222222222222222222222222222222222222222222222222222222222222', 'd2', 0, 'running', NULL, NULL, NULL, NULL);

            CREATE TABLE owner_native_admissions (
                inbox_id INTEGER PRIMARY KEY REFERENCES owner_turns(inbox_id),
                agent_id INTEGER NOT NULL,
                runtime_generation TEXT NOT NULL,
                runtime_owner TEXT NOT NULL,
                lease_id TEXT NOT NULL UNIQUE,
                turn INTEGER NOT NULL,
                claimed_at TEXT NOT NULL
            ) STRICT;
            INSERT INTO owner_native_admissions VALUES (1, 405, 'genhex', 'hosthex', 'leasehex', 1, '2026-12-15T00:00:00Z');

            CREATE TABLE owner_native_stops (
                command_id INTEGER PRIMARY KEY,
                inbox_id INTEGER NOT NULL REFERENCES owner_native_admissions(inbox_id),
                kind TEXT NOT NULL,
                deadline TEXT NOT NULL,
                outcome TEXT,
                checkpoint_id TEXT
            ) STRICT;
            INSERT INTO owner_native_stops VALUES (5, 1, 'interrupt', '2026-12-15T00:01:00Z', 'stopped', 'cp-1');

            CREATE TABLE owner_interrupt_results (
                reason_inbox_id INTEGER PRIMARY KEY REFERENCES owner_inbox(id),
                stopped_inbox_id INTEGER REFERENCES owner_turns(inbox_id)
            ) STRICT;
            INSERT INTO owner_interrupt_results VALUES (2, 1);

            CREATE TABLE owner_turn_work_items (
                inbox_id INTEGER NOT NULL REFERENCES owner_turns(inbox_id),
                generation INTEGER NOT NULL,
                item_id TEXT NOT NULL,
                item_json TEXT NOT NULL,
                ordinal INTEGER,
                UNIQUE (generation, inbox_id, item_id)
            ) STRICT;
            INSERT INTO owner_turn_work_items VALUES (1, 0, 'w:1', '{}', 0);

            CREATE TABLE owner_turn_timing (
                inbox_id INTEGER PRIMARY KEY REFERENCES owner_turns(inbox_id),
                started_at TEXT NOT NULL,
                ended_at TEXT
            ) STRICT;
            INSERT INTO owner_turn_timing VALUES (1, '2026-12-15T00:00:00Z', '2026-12-15T00:00:05Z');

            CREATE TABLE owner_directory_activity (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                revision INTEGER NOT NULL,
                last_active_at TEXT NOT NULL
            ) STRICT;
            INSERT INTO owner_directory_activity VALUES (1, 4, '2026-12-15T00:00:05Z');

            CREATE TABLE owner_turn_cancel_requests (
                inbox_id INTEGER PRIMARY KEY REFERENCES owner_turns(inbox_id)
            ) STRICT;
            INSERT INTO owner_turn_cancel_requests VALUES (2);

            CREATE TABLE owner_turn_steering (
                inbox_id INTEGER PRIMARY KEY REFERENCES owner_turns(inbox_id),
                foreground_id INTEGER NOT NULL REFERENCES owner_turns(inbox_id),
                in_context INTEGER NOT NULL DEFAULT 0
            ) STRICT;
            INSERT INTO owner_turn_steering VALUES (2, 1, 1);

            CREATE TABLE owner_questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                generation INTEGER NOT NULL,
                item TEXT NOT NULL,
                resolution TEXT,
                answer TEXT
            ) STRICT;
            INSERT INTO owner_questions VALUES (9, 0, '{"id":9}', 'answered', '{}');

            CREATE TABLE owner_question_operations (
                generation INTEGER NOT NULL,
                action TEXT NOT NULL,
                operation_key TEXT NOT NULL,
                digest TEXT NOT NULL,
                result TEXT NOT NULL,
                PRIMARY KEY (generation, action, operation_key)
            ) STRICT, WITHOUT ROWID;
            INSERT INTO owner_question_operations VALUES (0, 'ask', 'qk-1', 'qd-1', '[9]');

            CREATE TABLE owner_llm_usage_ledger (
                call_id TEXT PRIMARY KEY,
                turn_inbox_id INTEGER NOT NULL,
                occurred_at TEXT NOT NULL,
                billing_mode TEXT NOT NULL,
                model TEXT NOT NULL,
                calls INTEGER NOT NULL,
                tokens_in INTEGER NOT NULL,
                tokens_out INTEGER NOT NULL,
                tokens_reasoning INTEGER NOT NULL,
                cache_read INTEGER,
                cache_write_5m INTEGER NOT NULL DEFAULT 0,
                cache_write_1h INTEGER NOT NULL DEFAULT 0,
                cache_write_30m INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL,
                priced INTEGER NOT NULL
            ) STRICT;
            INSERT INTO owner_llm_usage_ledger VALUES ('call-1', 1, '2026-12-15T00:00:02Z', 'api', 'gpt', 1, 10, 5, 0, NULL, 0, 0, 0, 0.01, 1);
            CREATE INDEX idx_owner_llm_usage_ledger_occurred_at ON owner_llm_usage_ledger (occurred_at);

            CREATE TABLE owner_llm_usage_indexed_turns (
                inbox_id INTEGER PRIMARY KEY
            ) STRICT;
            INSERT INTO owner_llm_usage_indexed_turns VALUES (1);

            CREATE TABLE owner_interrupt_intents (
                operation_key TEXT PRIMARY KEY,
                target TEXT NOT NULL,
                digest TEXT NOT NULL,
                generation INTEGER NOT NULL,
                inbox_id INTEGER
            ) STRICT;
            INSERT INTO owner_interrupt_intents VALUES ('ik-1', 'a1', 'idig', 0, 1);
            """
        )
        # domain-owner-ok: sqlite migration from legacy owner schema
        for table in (
            "owner_schedule_definitions",
            "schedule_occurrences",
            "owner_schedule_read_entries",
            "owner_schedule_read_runtime",
        ):
            for event in ("INSERT", "UPDATE", "DELETE"):
                _ = conn.execute(
                    f"""
                    CREATE TRIGGER {table}_revision_{event.lower()}
                    AFTER {event} ON {table}
                    BEGIN
                      UPDATE owner_schedule_read_scope SET revision=revision+1 WHERE singleton=1;
                    END
                    """  # noqa: S608
                )


def _names(conn: sqlite3.Connection, sql: str, params: tuple[object, ...] = ()) -> set[str]:
    result: set[str] = set()
    for row in object_sequence(conn.execute(sql, params).fetchall()):
        match row:
            case (str() as name,):
                result.add(name)
            case _:
                raise AssertionError(f"unexpected sqlite metadata row: {row!r}")
    return result


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return _names(conn, "SELECT name FROM pragma_table_info(?)", (table,))


def _assert_triggers(conn: sqlite3.Connection) -> None:
    triggers: dict[str, str] = {}
    for row in object_sequence(
        conn.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'trigger'").fetchall()
    ):
        match row:
            case (str() as name, str() as sql):
                triggers[name] = sql
            case _:
                raise AssertionError(f"unexpected trigger row: {row!r}")
    # domain-owner-ok: sqlite migration from legacy owner schema
    legacy_names = {
        f"{prefix}_revision_{event}"
        for prefix in (
            "owner_schedule_definitions",
            "owner_schedule_read_entries",
            "owner_schedule_read_runtime",
        )
        for event in ("insert", "update", "delete")
    }
    assert legacy_names.isdisjoint(triggers)
    host_names = [
        f"{prefix}_revision_{event}"
        for prefix in (
            "host_schedule_definitions",
            "schedule_occurrences",
            "host_schedule_read_entries",
            "host_schedule_read_runtime",
        )
        for event in ("insert", "update", "delete")
    ]
    assert all(
        name in triggers and "host_schedule_read_scope" in triggers[name] for name in host_names
    )


def _assert_schema_objects(conn: sqlite3.Connection) -> None:
    tables = _names(conn, "SELECT name FROM sqlite_schema WHERE type = 'table'")
    assert set(_LEGACY_TABLES).isdisjoint(tables)
    assert set(_HOST_TABLES) <= tables
    assert conn.execute("SELECT version FROM agent_schema_migrations").fetchall() == [
        (AGENT_HOST_SCHEMA_VERSION,)
    ]
    # domain-owner-ok: sqlite migration from legacy owner schema
    expected_columns = (
        ("placement_link", "host_node", "owner_node"),
        ("schedule_occurrences", "host_generation", "owner_generation"),
        ("schedule_wake_intents", "host_generation", "owner_generation"),
        ("host_schedule_read_scope", "host_agent_id", "owner_agent_id"),
        ("host_native_admissions", "runtime_host", "runtime_owner"),
    )
    for table, new_col, old_col in expected_columns:
        cols = _columns(conn, table)
        assert new_col in cols and old_col not in cols

    indexes = _names(conn, "SELECT name FROM sqlite_schema WHERE type = 'index'")
    # domain-owner-ok: sqlite migration from legacy owner schema
    assert "idx_owner_llm_usage_ledger_occurred_at" not in indexes
    assert "idx_host_llm_usage_ledger_occurred_at" in indexes
    _assert_triggers(conn)


def _assert_preserved_rows(conn: sqlite3.Connection) -> None:
    expected_single_queries = (
        ("SELECT COUNT(*) FROM host_inbox", (2,)),
        ("SELECT received_at FROM host_inbox_received", ("2026-12-15T00:00:01Z",)),
        ("SELECT principal FROM host_inbox_receipts", ("operator:c",)),
        ("SELECT content FROM host_prior_chat_messages", ("prior",)),
        ("SELECT generation FROM host_provider_writer", (0,)),
        ("SELECT binding_id FROM host_resume_provider", ("b1",)),
        ("SELECT steps_json FROM host_agent_steps", ("[]",)),
        ("SELECT name FROM host_chat_attachments", ("f.txt",)),
        ("SELECT host_node FROM placement_link", ("mini",)),
        ("SELECT status FROM host_authority", ("active",)),
        ("SELECT host_agent_id, revision FROM host_schedule_read_scope", (405, 3)),
        ("SELECT host_generation FROM schedule_occurrences", (0,)),
        ("SELECT host_generation FROM schedule_wake_intents", (0,)),
        ("SELECT runtime_host FROM host_native_admissions", ("hosthex",)),
        ("SELECT outcome FROM host_native_stops", ("stopped",)),
        ("SELECT stopped_inbox_id FROM host_interrupt_results", (1,)),
        ("SELECT COUNT(*) FROM host_turns", (2,)),
        ("SELECT item_id FROM host_turn_work_items", ("w:1",)),
        ("SELECT ended_at FROM host_turn_timing", ("2026-12-15T00:00:05Z",)),
        ("SELECT revision FROM host_directory_activity", (4,)),
        ("SELECT inbox_id FROM host_turn_cancel_requests", (2,)),
        ("SELECT foreground_id FROM host_turn_steering", (1,)),
        ("SELECT resolution FROM host_questions", ("answered",)),
        ("SELECT result FROM host_question_operations", ("[9]",)),
        ("SELECT call_id FROM host_llm_usage_ledger", ("call-1",)),
        ("SELECT inbox_id FROM host_llm_usage_indexed_turns", (1,)),
        ("SELECT operation_key FROM host_interrupt_intents", ("ik-1",)),
    )
    for query, expected in expected_single_queries:
        assert conn.execute(query).fetchone() == expected
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def test_agent_db_migration_preserves_all_tables_columns_indexes_triggers_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "agent.db"
    _seed_full_legacy_agent_db(db_path)

    with read_transaction(db_path, timeout_s=5.0) as conn:
        assert agent_db_needs_host_migration(conn)

    assert ensure_agent_db_migrated(db_path, darwin=False, timeout_s=5.0)
    assert not ensure_agent_db_migrated(db_path, darwin=False, timeout_s=5.0)
    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        assert not migrate_agent_db(conn)

    with read_transaction(db_path, timeout_s=5.0) as conn:
        assert not agent_db_needs_host_migration(conn)
        _assert_schema_objects(conn)
        _assert_preserved_rows(conn)

    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute('UPDATE host_schedule_read_entries SET payload = \'{"id":7,"v":2}\'')
        _ = conn.execute("UPDATE schedule_occurrences SET state = 'completed'")
        assert conn.execute("SELECT revision FROM host_schedule_read_scope").fetchone() == (5,)


def test_agent_db_migration_fails_closed_on_conflicts_and_fk_violations(tmp_path: Path) -> None:
    conflict_db = tmp_path / "conflict.db"
    with write_transaction(conflict_db, darwin=False, timeout_s=5.0) as conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute("CREATE TABLE owner_inbox (id INTEGER PRIMARY KEY) STRICT")
        _ = conn.execute("CREATE TABLE host_inbox (id INTEGER PRIMARY KEY) STRICT")
    with (
        write_transaction(conflict_db, darwin=False, timeout_s=5.0) as conn,
        pytest.raises(RuntimeError, match="already exists"),
    ):
        _ = migrate_agent_db(conn)

    fk_db = tmp_path / "fk_broken.db"
    with write_transaction(fk_db, darwin=False, timeout_s=5.0) as conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute("CREATE TABLE owner_inbox (id INTEGER PRIMARY KEY) STRICT")
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute(
            "CREATE TABLE owner_turns (inbox_id INTEGER PRIMARY KEY REFERENCES owner_inbox(id)) STRICT"
        )
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute("INSERT INTO owner_turns (inbox_id) VALUES (999)")
    # Even if the caller catches inside an open write_transaction, SAVEPOINT rolls back cleanly.
    with (
        write_transaction(fk_db, darwin=False, timeout_s=5.0) as conn,
        pytest.raises(RuntimeError, match="foreign_key_check"),
    ):
        _ = migrate_agent_db(conn)
    with read_transaction(fk_db, timeout_s=5.0) as conn:
        assert agent_db_needs_host_migration(conn)
        # domain-owner-ok: sqlite migration from legacy owner schema
        assert conn.execute("SELECT inbox_id FROM owner_turns").fetchall() == [(999,)]


def test_agent_db_migration_rejects_active_tx_with_foreign_keys_enabled(tmp_path: Path) -> None:
    db_path = tmp_path / "fk_on.db"
    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute("CREATE TABLE owner_inbox (id INTEGER PRIMARY KEY) STRICT")
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        _ = conn.execute("PRAGMA foreign_keys = ON")
        _ = conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(RuntimeError, match="PRAGMA foreign_keys = OFF"):
            _ = migrate_agent_db(conn)
        _ = conn.execute("ROLLBACK")
    finally:
        conn.close()


def test_agent_db_migration_does_not_mutate_clean_host_db(tmp_path: Path) -> None:
    from hashlib import sha256

    db_path = tmp_path / "fresh_agent.db"
    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute("CREATE TABLE host_inbox (id INTEGER PRIMARY KEY) STRICT")
        _ = conn.execute("INSERT INTO host_inbox (id) VALUES (1)")
    before = sha256(db_path.read_bytes()).hexdigest()
    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        assert not migrate_agent_db(conn)
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'agent_schema_migrations'"
            ).fetchone()
            is None
        )
    with read_transaction(db_path, timeout_s=5.0) as conn:
        assert not agent_db_needs_host_migration(conn)
    assert not ensure_agent_db_migrated(db_path, darwin=False, timeout_s=5.0)
    assert sha256(db_path.read_bytes()).hexdigest() == before


def test_host_db_legacy_schedule_schema_migration(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-host.db"
    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.executescript(
            """
            CREATE TABLE owner_agent_number_head (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                namespace TEXT NOT NULL,
                next_ordinal INTEGER NOT NULL CHECK (next_ordinal >= 0)
            ) STRICT;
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
            INSERT INTO owner_agent_number_head VALUES (1, 'ns-1', 3);
            INSERT INTO owner_schedule_definitions VALUES (7, '{"kind":"cron"}');
            INSERT INTO owner_schedule_read_scope VALUES (1, 405, 1);
            INSERT INTO owner_schedule_read_entries VALUES (7, '{"id":7}');
            INSERT INTO owner_schedule_read_runtime VALUES (7, '{"running":false}');
            INSERT INTO schedule_occurrences VALUES ('7', '2026-12-16T00:00:00Z', 'queued', 0);
            INSERT INTO schedule_wake_intents VALUES ('7', '2026-12-16T00:00:00Z', 0, 'dig-1');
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

    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        assert migrate_host_db_legacy_owner_schema(conn)
        assert not migrate_host_db_legacy_owner_schema(conn)

    with write_transaction(db_path, darwin=False, timeout_s=5.0) as conn:
        assert not migrate_host_db_legacy_owner_schema(conn)
        _assert_triggers(conn)
        _ = conn.execute('UPDATE host_schedule_read_entries SET payload = \'{"id":7,"v":2}\'')
        _ = conn.execute("UPDATE schedule_occurrences SET state = 'done'")
        assert conn.execute(
            "SELECT host_agent_id, revision FROM host_schedule_read_scope"
        ).fetchone() == (
            405,
            3,
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
