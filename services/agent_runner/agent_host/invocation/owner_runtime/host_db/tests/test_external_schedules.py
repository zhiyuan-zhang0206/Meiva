from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from base.host.boundary.untyped import object_sequence
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.external_schedules import (
    ExternalScheduleStore,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.schema import (
    HOST_SCHEMA_VERSION,
    ensure_host_schema,
)


def test_external_schedules_crud_recurring_and_due_claims(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalScheduleStore()
    target_uuid = str(UUID("0190a000-0000-7000-8000-000000000405"))
    creator_uuid = str(UUID("0190a000-0000-7000-8000-000000009001"))
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)

    with host_db_connection(db_path) as conn:
        with pytest.raises(ValueError, match="Unsigned script"):
            _ = store.create_schedule(
                conn,
                name="bad-script",
                description=None,
                trigger_kind="every",
                target_agent_uuid=target_uuid,
                target_alias=405,
                creator_agent_uuid=creator_uuid,
                creator_alias=9001,
                message=None,
                script="print('hi')",
                interval_seconds=60,
                machine="mini",
                now=t0,
            )

        with pytest.raises(ValueError, match="interval_seconds"):
            _ = store.create_schedule(
                conn,
                name="too-fast",
                description=None,
                trigger_kind="every",
                target_agent_uuid=target_uuid,
                target_alias=405,
                creator_agent_uuid=creator_uuid,
                creator_alias=9001,
                message="ping",
                interval_seconds=10,
                machine="mini",
                now=t0,
            )

        every_sched = store.create_schedule(
            conn,
            name="health-check",
            description="Every 60s",
            trigger_kind="every",
            target_agent_uuid=target_uuid,
            target_alias=405,
            creator_agent_uuid=creator_uuid,
            creator_alias=9001,
            message="Check health",
            interval_seconds=60,
            timezone="UTC",
            timeout_seconds=300,
            machine="mini",
            now=t0,
        )
        assert every_sched.next_launch_at == "2026-12-15T12:01:00Z"
        assert every_sched.status == "scheduled"

        cron_sched = store.create_schedule(
            conn,
            name="hourly-sync",
            description=None,
            trigger_kind="cron",
            target_agent_uuid=target_uuid,
            target_alias=405,
            creator_agent_uuid=None,
            creator_alias=None,
            message="Sync now",
            cron_expr="0 * * * *",
            timezone="Asia/Shanghai",
            machine="mini",
            now=t0,
        )
        assert cron_sched.next_launch_at == "2026-12-15T13:00:00Z"

        at_sched = store.create_schedule(
            conn,
            name="one-shot",
            description=None,
            trigger_kind="at",
            target_agent_uuid=target_uuid,
            target_alias=405,
            creator_agent_uuid=creator_uuid,
            creator_alias=9001,
            message="Run once",
            run_at="2026-12-15T12:00:30Z",
            machine="mini",
            now=t0,
        )
        assert at_sched.next_launch_at == "2026-12-15T12:00:30Z"
        assert len(store.list_schedules(conn)) == 3

        assert store.claim_due_schedules(conn, now=t0) == []
        t1 = t0 + timedelta(seconds=65)
        due = store.claim_due_schedules(conn, now=t1)
        assert [(rec.id, slot) for rec, slot in due] == [
            (at_sched.id, "2026-12-15T12:00:30Z"),
            (every_sched.id, "2026-12-15T12:01:00Z"),
        ]

        at_after = store.get_schedule(conn, at_sched.id)
        every_after = store.get_schedule(conn, every_sched.id)
        assert at_after is not None and at_after.status == "completed" and not at_after.enabled
        assert (
            every_after is not None
            and every_after.status == "scheduled"
            and every_after.next_launch_at == "2026-12-15T12:02:05Z"
        )

        disabled = store.manage_schedule(conn, cron_sched.id, "disable", now=t1)
        assert not disabled.enabled and disabled.status == "stopped"
        enabled = store.manage_schedule(conn, cron_sched.id, "enable", now=t1)
        assert enabled.enabled and enabled.status == "scheduled"
        cancelled = store.manage_schedule(conn, cron_sched.id, "cancel", now=t1)
        assert not cancelled.enabled and cancelled.status == "cancelled"
        with pytest.raises(ValueError, match="cancelled"):
            _ = store.manage_schedule(conn, cron_sched.id, "enable", now=t1)


def test_v7_to_v8_migration_renames_legacy_schedule_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "v7_host.db"
    target_uuid = str(UUID("0190a000-0000-7000-8000-000000000405"))
    creator_uuid = str(UUID("0190a000-0000-7000-8000-000000009001"))
    with closing(sqlite3.connect(db_path)) as conn:
        _ = conn.execute(
            """
            CREATE TABLE external_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT,
                trigger_kind TEXT NOT NULL CHECK (trigger_kind IN ('at', 'cron', 'every')),
                target_agent_uuid TEXT NOT NULL,
                target_alias INTEGER,
                owner_agent_uuid TEXT,
                owner_alias INTEGER,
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
            """
        )
        _ = conn.execute(
            """
            INSERT INTO external_schedules (
                name, description, trigger_kind, target_agent_uuid, target_alias,
                owner_agent_uuid, owner_alias, message, run_at, cron_expr, interval_seconds,
                timezone, timeout_seconds, next_launch_at, enabled, status, last_error,
                machine, created_at, updated_at
            ) VALUES (
                'legacy-ping', NULL, 'every', ?, 405, ?, 9001, 'Check health',
                NULL, NULL, 60, 'UTC', 600, '2026-12-15T12:01:00Z', 1, 'scheduled',
                NULL, 'mini', '2026-12-15T12:00:00Z', '2026-12-15T12:00:00Z'
            )
            """,
            (target_uuid, creator_uuid),
        )
        assert ensure_host_schema(conn, applied_at="2026-12-15T12:00:00Z") == HOST_SCHEMA_VERSION
        assert ensure_host_schema(conn, applied_at="2026-12-15T12:05:00Z") == HOST_SCHEMA_VERSION
        cols = {
            row[0]
            for row in object_sequence(
                conn.execute("SELECT name FROM pragma_table_info('external_schedules')").fetchall()
            )
            if isinstance(row, tuple) and row and isinstance(row[0], str)
        }
        assert {"creator_agent_uuid", "creator_alias"} <= cols
        assert "owner_agent_uuid" not in cols and "owner_alias" not in cols
        rows = ExternalScheduleStore().list_schedules(conn)
        assert len(rows) == 1
        assert rows[0].creator_agent_uuid == creator_uuid
        assert rows[0].creator_alias == 9001
        assert rows[0].to_wire()["creator_agent_uuid"] == creator_uuid
