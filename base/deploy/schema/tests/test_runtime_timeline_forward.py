from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import LiteralString, cast
from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.postgres import PostgresSaver

from base.cluster.authority import ensure_groups
from base.cluster.dataplane.pg_admin import owner_conninfo, owner_session
from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig
from base.cluster.dataplane.pg_tools import throwaway_postgres
from base.cluster.derive import swap_db
from base.cluster.provision import provision_database
from base.deploy.schema.forward_apply import apply_forward_sql, verify_forward_contract
from base.deploy.schema.forward_markers import (
    AGENT_STATUS_NORMALIZATION,
    FORWARD_MIGRATIONS,
    RETIRE_LEGACY_AGENT_SETTINGS,
    RETIRE_LIFECYCLE_INTERVAL_TRIGGER,
    RUNTIME_PUBLICATION_FEED_INDEX,
    RUNTIME_PUBLICATION_REFERENCE,
    RUNTIME_TIMELINE_INDEX,
    RUNTIME_USAGE_RECEIPTS,
    forward_by_name,
)
from base.deploy.schema.migration_errors import MigrationFailed
from base.deploy.schema.migration_layout import MIGRATIONS_DIR
from base.deploy.schema.migrations import (
    RUNTIME_EFFECTS_GATEWAY_READ,
    applied_migration_names,
    apply_pending_migrations,
    check_schema_version,
)
from base.deploy.schema.tests.migration_support import SCHEMA_SQL, throwaway_database
from base.host.db_authority.model import GATEWAY_GROUP, RUNNER_GROUP, Groups


def test_e_recognizes_index_and_pins_compatible_release(
    db_conn: psycopg.Connection,
) -> None:
    markers = forward_by_name(FORWARD_MIGRATIONS)
    for name in (
        RUNTIME_TIMELINE_INDEX,
        RUNTIME_PUBLICATION_REFERENCE,
        RUNTIME_PUBLICATION_FEED_INDEX,
        RUNTIME_USAGE_RECEIPTS,
    ):
        marker = markers[name]
        assert marker.compatible_release == "8ff7f242b82ac8ff172a3026a637f1d13b2463af"
        verify_forward_contract(db_conn, marker)
    with pytest.raises(MigrationFailed):
        verify_forward_contract(
            db_conn, replace(markers[RUNTIME_TIMELINE_INDEX], verify="SELECT false")
        )


@pytest.fixture(params=(False, True), ids=("no-gateway-group", "gateway-group-present"))
def empty_migration_database(
    request: pytest.FixtureRequest,
    throwaway_config: ThrowawayConfig,
    postgres_access: None,
) -> Iterator[str]:
    with throwaway_postgres(config=throwaway_config, watch_stalls=False) as url:
        if request.param:
            with psycopg.connect(url, autocommit=True) as conn:
                _ = conn.execute("CREATE ROLE meiva_gateway NOLOGIN")
        yield url


def test_empty_database_applies_migrations_and_converges_the_gateway_grant(
    empty_migration_database: str, tmp_path: Path
) -> None:
    identity = "meiva_test_effects_grant"
    admin_url = swap_db(empty_migration_database, "postgres")
    assert provision_database(identity, base_admin_url=admin_url)
    with PostgresSaver.from_conn_string(
        owner_conninfo(admin_url, database=identity, owner=identity)
    ) as saver:
        saver.setup()
    with owner_session(admin_url, database=identity, owner=identity, autocommit=True) as owner:
        _ = apply_pending_migrations(
            owner, machine_name=lambda: "test-runner", migrations_dir=MIGRATIONS_DIR, home=tmp_path
        )
        assert RUNTIME_EFFECTS_GATEWAY_READ in applied_migration_names(owner)
    with psycopg.connect(swap_db(admin_url, identity), autocommit=True) as admin:
        ensure_groups(
            admin,
            owner=identity,
            database=identity,
            groups=Groups(gateway=GATEWAY_GROUP, runner=RUNNER_GROUP),
        )
        assert admin.execute(
            "SELECT has_table_privilege('meiva_gateway', 'public.agent_runtime_effects', 'SELECT'), "
            "has_table_privilege('meiva_gateway', 'public.agent_runtime_effects', 'INSERT,UPDATE,DELETE')"
        ).fetchone() == (True, False)
        check_schema_version(admin, migrations_dir=MIGRATIONS_DIR)


def test_publication_expand_times_out_and_can_be_retried(db_url: str) -> None:
    name = RUNTIME_PUBLICATION_REFERENCE
    marker = forward_by_name(FORWARD_MIGRATIONS)[name]
    path = next(MIGRATIONS_DIR.rglob(f"{name}.sql"))
    with (
        throwaway_database("publication_lock") as url,
        psycopg.connect(url, autocommit=True) as migration,
    ):
        migration.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        migration.execute("ALTER TABLE agent_publications DROP COLUMN runtime_source_key")
        migration.execute("DELETE FROM schema_migrations WHERE name=%s", (name,))
        migration.execute("SET statement_timeout = '2s'")
        with psycopg.connect(url) as reader:
            reader.execute("SELECT content FROM agent_publications").fetchall()
            with pytest.raises(MigrationFailed) as failure:
                apply_forward_sql(migration, marker, path)
            assert isinstance(failure.value.__cause__, psycopg.errors.LockNotAvailable)
            assert (
                migration.execute(
                    "SELECT 1 FROM schema_migrations WHERE name=%s", (name,)
                ).fetchone()
                is None
            )
            with psycopg.connect(url, options="-c statement_timeout=1000") as feed:
                assert feed.execute("SELECT content FROM agent_publications").fetchall() == []
        assert migration.execute("SHOW lock_timeout").fetchone() == ("0",)
        apply_forward_sql(migration, marker, path)
        verify_forward_contract(migration, marker)
        assert migration.execute(
            "SELECT 1 FROM schema_migrations WHERE name=%s", (name,)
        ).fetchone() == (1,)


_RETIRE_TERMINATED = "20261205T051025_retire-terminated-agent-schema"


def _restore_pre_termination_contract(conn: psycopg.Connection) -> None:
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
    schedule_migration = next(MIGRATIONS_DIR.rglob("*_drop-schedule-owner-terminate.sql"))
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
    visibility = "20261130T043400_agent-display-to-user"
    normalization = markers[AGENT_STATUS_NORMALIZATION]
    assert normalization.dependencies == {visibility, RETIRE_LIFECYCLE_INTERVAL_TRIGGER}
    assert normalization.compatible_release == "8ff7f242b82ac8ff172a3026a637f1d13b2463af"

    with (
        throwaway_database("agent_status_contract") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _ = conn.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        _restore_pre_termination_contract(conn)
        forward_steps = (
            visibility,
            RETIRE_LIFECYCLE_INTERVAL_TRIGGER,
            AGENT_STATUS_NORMALIZATION,
            RETIRE_LEGACY_AGENT_SETTINGS,
        )
        _ = conn.execute(
            "DELETE FROM schema_migrations WHERE name = ANY(%s)",
            ([*forward_steps, _RETIRE_TERMINATED],),
        )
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
            _ = apply_pending_migrations(
                conn,
                machine_name=lambda: "test-runner",
                migrations_dir=MIGRATIONS_DIR,
                home=MIGRATIONS_DIR.parent,
            )
        for name in forward_steps:
            apply_forward_sql(conn, markers[name], next(MIGRATIONS_DIR.rglob(f"{name}.sql")))
            if name == visibility:
                _ = conn.execute("UPDATE agents_meta SET display_to_user = FALSE WHERE id = 96103")

        _ = conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source) "
            "VALUES (96101, '', 'resurrect', 'system')"
        )
        with pytest.raises(MigrationFailed, match="Settle outstanding terminate and resurrect"):
            _ = apply_pending_migrations(
                conn,
                machine_name=lambda: "test-runner",
                migrations_dir=MIGRATIONS_DIR,
                home=MIGRATIONS_DIR.parent,
            )
        assert _RETIRE_TERMINATED not in applied_migration_names(conn)
        _ = conn.execute("UPDATE inbound_messages SET status = 'done' WHERE kind = 'resurrect'")
        assert apply_pending_migrations(
            conn,
            machine_name=lambda: "test-runner",
            migrations_dir=MIGRATIONS_DIR,
            home=MIGRATIONS_DIR.parent,
        ) == [_RETIRE_TERMINATED]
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
        ).fetchall() == [(0, False, "stranded_wake"), (1, True, None)]
        with pytest.raises(psycopg.errors.CheckViolation):
            _ = conn.execute("UPDATE agents_meta SET status = 'terminated' WHERE id=96101")


def test_runtime_timestamp_migration_accepts_only_empty_or_ordered_pairs(db_url: str) -> None:
    _ = db_url
    name = "20261204T052113_runtime-event-timestamps"
    migration = next(MIGRATIONS_DIR.rglob(f"{name}.sql"))
    with (
        throwaway_database("timeline_time_pairs") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _ = conn.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        _ = conn.execute(
            "ALTER TABLE agent_runtime_events DROP COLUMN started_at, DROP COLUMN ended_at, "
            "DROP COLUMN turn_anchor"
        )
        with conn.transaction():
            _ = conn.execute(cast(LiteralString, migration.read_text()))
        _assert_runtime_time_pairs(conn)


def _assert_runtime_time_pairs(conn: psycopg.Connection) -> None:
    agent, context = 96121, uuid4()
    _ = conn.execute("INSERT INTO agents (id) VALUES (%s)", (agent,))
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by) VALUES (%s,0,'meiva','birth')",
        (agent,),
    )
    _ = conn.execute(
        "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) VALUES (%s,0,%s,true)",
        (agent, context),
    )
    t0, t1 = "2026-12-04T05:00:00.010Z", "2026-12-04T05:00:00.200Z"

    def insert(seq: int, start: str | None, end: str | None) -> None:
        _ = conn.execute(
            """
            INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,
                   semantic_digest,provenance,visible,quote_eligible,fact_code,started_at,ended_at)
            VALUES (%s,%s,0,%s,'history_gap',%s,%s,'host',true,false,0,%s,%s)
            """,
            (agent, seq, context, bytes([seq]) * 32, bytes(32), start, end),
        )

    insert(1, None, None)
    insert(2, t0, t1)
    for start, end in ((None, t1), (t0, None), (t1, t0)):
        with pytest.raises(psycopg.errors.CheckViolation) as raised:
            insert(3, start, end)
        assert raised.value.diag.constraint_name == "agent_runtime_events_time_order_check"
