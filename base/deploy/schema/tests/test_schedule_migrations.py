from __future__ import annotations

from typing import LiteralString, cast

import psycopg
import pytest
from psycopg.types.json import Jsonb

from base.deploy.schema.migration_layout import MIGRATIONS_DIR
from base.deploy.schema.tests.migration_support import SCHEMA_SQL, throwaway_database

_DROP_DAEMON = next(MIGRATIONS_DIR.rglob("20261117T100900_drop-schedule-daemon-trigger.sql"))
_DROP_OWNER_POLICY = next(MIGRATIONS_DIR.rglob("*_drop-schedule-owner-terminate.sql"))


def _schedule_contract(conn: psycopg.Connection) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid='schedules'::regclass AND conname LIKE 'schedules_trigger_%' "
        "ORDER BY conname"
    ).fetchall()


def _restore_daemon_schema(conn: psycopg.Connection) -> None:
    _ = conn.execute(
        "ALTER TABLE schedules DROP CONSTRAINT schedules_trigger_kind_check, "
        "DROP CONSTRAINT schedules_trigger_payload_check, "
        "ALTER COLUMN trigger_kind SET DEFAULT 'daemon', "
        "ADD CONSTRAINT schedules_trigger_kind_check "
        "CHECK (trigger_kind IN ('at', 'cron', 'every', 'daemon'))"
    )


def test_declarative_schema_matches_upgrade_and_rejects_daemon(db_url: str) -> None:
    _ = db_url
    with (
        throwaway_database("schedule_daemon_retirement") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _ = conn.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        baseline = _schedule_contract(conn)
        _restore_daemon_schema(conn)
        _ = conn.execute(cast(LiteralString, _DROP_DAEMON.read_text()))
        assert _schedule_contract(conn) == baseline
        assert conn.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name='schedules' AND column_name='trigger_kind'"
        ).fetchone() == (None,)
        _ = conn.execute(
            "INSERT INTO schedules (name, script, command, machine, trigger_kind, run_at) "
            "VALUES ('once', 'pass', 'python run.py', 'test', 'at', now())"
        )
        with pytest.raises(psycopg.errors.CheckViolation) as rejected:
            _ = conn.execute(
                "INSERT INTO schedules (name, script, command, machine, trigger_kind) "
                "VALUES ('resident', 'pass', 'python run.py', 'test', 'daemon')"
            )
        assert rejected.value.diag.constraint_name == "schedules_trigger_kind_check"


def test_upgrade_preserves_unconverted_rows_and_refuses_retirement(db_url: str) -> None:
    _ = db_url
    with (
        throwaway_database("schedule_daemon_refusal") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _ = conn.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        _restore_daemon_schema(conn)
        _ = conn.execute(
            "INSERT INTO schedules (name, script, command, machine) "
            "VALUES ('resident', 'pass', 'python run.py', 'test')"
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            _ = conn.execute(cast(LiteralString, _DROP_DAEMON.read_text()))
        assert conn.execute("SELECT name, trigger_kind FROM schedules").fetchall() == [
            ("resident", "daemon")
        ]


def test_drop_schedule_policy_requires_active_keep_reconciliation(db_url: str) -> None:
    _ = db_url
    with (
        throwaway_database("schedule_policy") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _ = conn.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        _ = conn.execute(
            "ALTER TABLE schedules ADD COLUMN on_owner_terminate TEXT NOT NULL DEFAULT 'cancel'"
        )
        _ = conn.execute("INSERT INTO agents (id, label) VALUES (42, 'schedule owner')")
        _ = conn.execute(
            "INSERT INTO agents_meta (id, status, machine) VALUES (42, 'idling', 'test')"
        )
        _ = conn.execute(
            "INSERT INTO schedules "
            "(name, script, command, machine, owner_agent_id, trigger_kind, interval_seconds, "
            "on_owner_terminate, status, enabled) "
            "VALUES ('active', 'pass', 'python run.py', 'test', 42, 'every', 60, 'keep', "
            "'scheduled', TRUE), "
            "('stopped', 'pass', 'python run.py', 'test', 42, 'every', 60, 'keep', "
            "'stopped', FALSE)"
        )
        fields = {"owner_agent_id": 42, "on_owner_terminate": "cancel"}
        before = [None] * 26 + ["cancel", "2030-01-01T00:00:00+00:00", 42]
        _ = conn.execute(
            "INSERT INTO schedule_operation_receipts (operation_key, request, response) "
            "VALUES ('operation', %s, %s)",
            (Jsonb({"fields": fields}), Jsonb(before)),
        )

        migration = cast(LiteralString, _DROP_OWNER_POLICY.read_text())
        with (
            pytest.raises(psycopg.errors.RaiseException, match="Reconcile their ownership"),
            conn.transaction(),
        ):
            _ = conn.execute(migration)
        assert conn.execute("SELECT response FROM schedule_operation_receipts").fetchone() == (
            before,
        )

        _ = conn.execute("UPDATE schedules SET owner_agent_id = NULL WHERE name = 'active'")
        with conn.transaction():
            _ = conn.execute(migration)
        assert conn.execute(
            "SELECT request, response FROM schedule_operation_receipts"
        ).fetchone() == ({"fields": {"owner_agent_id": 42}}, before[:26] + before[27:])

        _ = conn.execute("UPDATE agents_meta SET status = 'terminated' WHERE id = 42")
        assert conn.execute(
            "SELECT name, owner_agent_id, enabled, status FROM schedules ORDER BY name"
        ).fetchall() == [
            ("active", None, True, "scheduled"),
            ("stopped", 42, False, "cancelled"),
        ]
