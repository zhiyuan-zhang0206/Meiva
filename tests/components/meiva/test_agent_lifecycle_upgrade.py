from collections.abc import Iterator
from pathlib import Path
from typing import LiteralString, cast
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import apply_hosted_lifecycle
from base.agents.recovery.breaker import admit_pending_wake
from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import (
    AGENT_STATUS_NORMALIZATION,
    FORWARD_MIGRATIONS,
    RETIRE_LEGACY_AGENT_SETTINGS,
    RETIRE_LIFECYCLE_INTERVAL_TRIGGER,
    forward_by_name,
)
from base.deploy.schema.migration_errors import MigrationFailed
from base.deploy.schema.migration_layout import MIGRATIONS_DIR
from base.deploy.schema.migrations import (
    applied_migration_names,
    apply_pending_migrations,
    check_schema_version,
)
from base.deploy.schema.tests.migration_support import throwaway_database
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.pending_wakes import scan_rows

_REPO_ROOT = Path(__file__).resolve().parents[3]
_RETIRE_TERMINATED = "20261205T051025_retire-terminated-agent-schema"
_VISIBILITY = "20261130T043400_agent-display-to-user"
_FORWARD_STEPS = (
    _VISIBILITY,
    RETIRE_LIFECYCLE_INTERVAL_TRIGGER,
    AGENT_STATUS_NORMALIZATION,
    RETIRE_LEGACY_AGENT_SETTINGS,
)


def _apply_migrations(conn: psycopg.Connection) -> list[str]:
    return apply_pending_migrations(
        conn,
        machine_name=lambda: "test-runner",
        migrations_dir=MIGRATIONS_DIR,
        home=MIGRATIONS_DIR.parent,
    )


def _prepare_legacy_schema(conn: psycopg.Connection) -> None:
    _ = conn.execute(cast(LiteralString, (_REPO_ROOT / "db/schema.sql").read_text()))
    _ = _apply_migrations(conn)
    _ = conn.execute(
        "DELETE FROM schema_migrations WHERE name = ANY(%s)",
        ([*_FORWARD_STEPS, _RETIRE_TERMINATED],),
    )
    _ = conn.execute(
        """
        ALTER TABLE agents_meta DROP CONSTRAINT agents_meta_status_check,
            ADD CONSTRAINT agents_meta_status_check
                CHECK (status IN ('running', 'idling', 'terminated')),
            ADD COLUMN termination_source TEXT,
            DROP COLUMN display_to_user;
        ALTER TABLE inbound_messages DROP CONSTRAINT inbound_messages_retired_lifecycle_done;
        CREATE INDEX agents_meta_live_roster_idx ON agents_meta (id) WHERE status <> 'terminated';

        CREATE FUNCTION record_agent_lifecycle_interval() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status <> 'terminated'
                AND (TG_OP = 'INSERT' OR OLD.status = 'terminated') THEN
                INSERT INTO agent_lifecycle_intervals (agent_id, started_at)
                VALUES (NEW.id, clock_timestamp());
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER agents_meta_lifecycle_interval
            AFTER INSERT OR UPDATE OF status ON agents_meta
            FOR EACH ROW EXECUTE FUNCTION record_agent_lifecycle_interval();
        """
    )
    schedule_migration = (
        _REPO_ROOT / "migrations/2026/12/05/04/20261205T041400_drop-schedule-owner-terminate.sql"
    )
    function = schedule_migration.read_text().split(
        "CREATE OR REPLACE FUNCTION cancel_agent_schedules_on_termination()", 1
    )[1]
    _ = conn.execute(
        cast(
            LiteralString,
            "CREATE OR REPLACE FUNCTION cancel_agent_schedules_on_termination()" + function,
        )
    )
    _ = conn.execute(
        "CREATE TRIGGER agents_meta_cancel_schedules AFTER UPDATE OF status ON agents_meta "
        "FOR EACH ROW EXECUTE FUNCTION cancel_agent_schedules_on_termination()"
    )


def test_status_normalization_and_retirement_preserve_historical_fences(db_url: str) -> None:
    _ = db_url
    markers = forward_by_name(FORWARD_MIGRATIONS)
    normalization = markers[AGENT_STATUS_NORMALIZATION]
    assert normalization.dependencies == {_VISIBILITY, RETIRE_LIFECYCLE_INTERVAL_TRIGGER}
    assert normalization.compatible_release == "8ff7f242b82ac8ff172a3026a637f1d13b2463af"

    with (
        throwaway_database("agent_status_contract") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _prepare_legacy_schema(conn)
        _ = conn.execute("INSERT INTO agents (id) VALUES (96101), (96102), (96103)")
        _ = conn.execute(
            "INSERT INTO agents_meta (id, status, termination_source, permanent_reject_streak, "
            "recovery_halted_at, wake_suppressed_until, wake_suppress_reason) VALUES "
            "(96101, 'terminated', 'user', 1, now() - interval '1 hour', now(), 'stranded_wake'), "
            "(96102, 'idling', NULL, 1, now(), NULL, NULL), "
            "(96103, 'running', NULL, 0, NULL, NULL, NULL)"
        )
        _ = conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source, status) VALUES "
            "(96101, 'pre-kill backlog', 'chat', 'user', 'pending'), "
            "(96101, 'old claim', 'chat', 'user', 'claimed'), "
            "(96101, '', 'terminate', 'user', 'done'), "
            "(96101, 'new message', 'chat', 'user', 'pending')"
        )
        _ = conn.execute(
            "INSERT INTO user_settings(key) VALUES ('display.show_terminated'), "
            "('display.show_agent_status'), ('display.sidebar_view_mode'), "
            "('display.sidebar_sort'), ('display.show_hidden_agents')"
        )

        with pytest.raises(MigrationFailed, match="agent status normalization"):
            _ = _apply_migrations(conn)
        for name in _FORWARD_STEPS:
            apply_forward_sql(conn, markers[name], next(MIGRATIONS_DIR.rglob(f"{name}.sql")))
            if name == _VISIBILITY:
                _ = conn.execute("UPDATE agents_meta SET display_to_user = FALSE WHERE id = 96103")

        _ = conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source) "
            "VALUES (96101, '', 'resurrect', 'system')"
        )
        with pytest.raises(MigrationFailed, match="Settle outstanding terminate and resurrect"):
            _ = _apply_migrations(conn)
        assert _RETIRE_TERMINATED not in applied_migration_names(conn)
        _ = conn.execute("UPDATE inbound_messages SET status = 'done' WHERE kind = 'resurrect'")
        assert _apply_migrations(conn) == [_RETIRE_TERMINATED]
        check_schema_version(conn, migrations_dir=MIGRATIONS_DIR)
        assert conn.execute(
            "SELECT status, display_to_user FROM agents_meta ORDER BY id"
        ).fetchall() == [("idling", False), ("idling", True), ("running", False)]
        assert conn.execute(
            "SELECT COUNT(*) FROM agent_lifecycle_intervals WHERE agent_id=96101"
        ).fetchone() == (0,)
        assert conn.execute("SELECT key FROM user_settings").fetchall() == [
            ("display.show_hidden_agents",)
        ]
        assert conn.execute(
            "SELECT content, status, payload->>'consumed_without_execution' "
            "FROM inbound_messages ORDER BY id"
        ).fetchall() == [
            ("pre-kill backlog", "done", "true"),
            ("old claim", "done", "true"),
            ("", "done", None),
            ("new message", "pending", None),
            ("", "done", None),
        ]
        assert conn.execute(
            "SELECT permanent_reject_streak, recovery_halted_at IS NOT NULL, wake_suppress_reason "
            "FROM agents_meta WHERE id IN (96101, 96102) ORDER BY id"
        ).fetchall() == [(1, True, "stranded_wake"), (1, True, None)]
        with pytest.raises(psycopg.errors.CheckViolation):
            _ = conn.execute("UPDATE agents_meta SET status = 'terminated' WHERE id=96101")


@pytest.fixture
def pre_retirement_db(db_url: str) -> Iterator[tuple[str, psycopg.Connection]]:
    _ = db_url
    markers = forward_by_name(FORWARD_MIGRATIONS)
    with (
        throwaway_database("agent_retirement") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _prepare_legacy_schema(conn)
        for name in _FORWARD_STEPS:
            apply_forward_sql(conn, markers[name], next(MIGRATIONS_DIR.rglob(f"{name}.sql")))
        yield url, conn


async def test_retirement_preserves_halt_for_background_wake(
    pre_retirement_db: tuple[str, psycopg.Connection],
) -> None:
    url, conn = pre_retirement_db
    aid = 96101
    _ = conn.execute("INSERT INTO agents (id) VALUES (%s)", (aid,))
    _ = conn.execute(
        "INSERT INTO agents_meta (id, status, machine, permanent_reject_streak, "
        "recovery_halted_at) "
        "VALUES (%s, 'idling', 'test-runner', 1, now() - interval '1 hour')",
        (aid,),
    )
    _ = conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status) VALUES "
        "(%s, '', 'terminate', 'user', 'done'), "
        "(%s, 'background notification', 'chat', 'schedule:1', 'pending')",
        (aid, aid),
    )
    assert _apply_migrations(conn) == [_RETIRE_TERMINATED]
    async with AsyncConnectionPool[psycopg.AsyncConnection](url) as pool:
        assert await scan_rows(pool, "test-runner") == []
        assert not await admit_pending_wake(pool, aid)

    assert conn.execute(
        "SELECT status FROM inbound_messages WHERE agent_id=%s AND kind='chat'", (aid,)
    ).fetchone() == ("pending",)


async def test_retirement_allows_claimed_restart_to_finish(
    pre_retirement_db: tuple[str, psycopg.Connection],
) -> None:
    url, conn = pre_retirement_db
    aid = 96101
    incarnation = RuntimeIncarnation(aid, uuid4(), uuid4())
    _ = conn.execute("INSERT INTO agents (id) VALUES (%s)", (aid,))
    _ = conn.execute(
        "INSERT INTO agents_meta (id, status, machine, runtime_generation, runtime_owner) "
        "VALUES (%s, 'running', 'test-runner', %s, %s)",
        (aid, incarnation.generation, incarnation.owner),
    )
    _ = conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status, claimed_at) VALUES "
        "(%s, 'claimed restart', 'restart', 'user', 'claimed', now()), "
        "(%s, '', 'terminate', 'user', 'done', now())",
        (aid, aid),
    )
    assert _apply_migrations(conn) == [_RETIRE_TERMINATED]
    async with AsyncConnectionPool[psycopg.AsyncConnection](url) as pool:
        assert await scan_rows(pool, "test-runner") == [aid]
        result = await apply_hosted_lifecycle(pool, incarnation, resume_turn=True)

    assert result is not None and result.kind == "restart"
    assert conn.execute(
        "SELECT status, payload->>'lifecycle_release' FROM inbound_messages "
        "WHERE agent_id=%s AND kind='restart'",
        (aid,),
    ).fetchone() == ("done", "true")
    assert conn.execute(
        "SELECT status, runtime_owner, runtime_generation FROM agents_meta WHERE id=%s", (aid,)
    ).fetchone() == ("idling", None, None)
    assert conn.execute(
        "SELECT status, payload->>'note_tag' FROM inbound_messages "
        "WHERE agent_id=%s AND kind='system_note'",
        (aid,),
    ).fetchone() == ("pending", "lifecycle_restart")
