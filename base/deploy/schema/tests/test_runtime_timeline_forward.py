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
from base.db.code_version_gate import ProcessDbGate, read_minimum_code_version
from base.deploy.schema.forward_apply import apply_forward_sql, verify_forward_contract
from base.deploy.schema.forward_fence import raise_minimum, require_drained_writers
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
from base.deploy.schema.migration_errors import MigrationError, MigrationFailed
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


@pytest.mark.parametrize("grant_recorded", (False, True), ids=("pending-grant", "historical-stamp"))
def test_ordinary_upgrade_skips_timeline_and_expand_preserves_old_publications(
    empty_migration_database: str, grant_recorded: bool
) -> None:
    root = MIGRATIONS_DIR
    names = (
        RUNTIME_TIMELINE_INDEX,
        RUNTIME_PUBLICATION_REFERENCE,
        RUNTIME_PUBLICATION_FEED_INDEX,
        RUNTIME_USAGE_RECEIPTS,
    )
    markers = forward_by_name(FORWARD_MIGRATIONS)
    url = empty_migration_database
    with psycopg.connect(url, autocommit=True) as conn:
        _ = conn.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        with PostgresSaver.from_conn_string(url) as saver:
            saver.setup()
        conn.execute("DROP TABLE agent_runtime_usage_receipts")
        conn.execute("DROP FUNCTION guard_runtime_usage_receipt()")
        conn.execute("DROP INDEX IF EXISTS agent_publications_visible_by_agent")
        conn.execute("ALTER TABLE agent_publications DROP COLUMN runtime_source_key")
        conn.execute(
            "DROP TABLE agent_runtime_streams, agent_runtime_events, agent_runtime_legacy_aliases, "
            "agent_runtime_import_proofs, agent_runtime_effect_cursors, agent_runtime_effects CASCADE"
        )
        conn.execute(
            "DELETE FROM schema_migrations WHERE name=ANY(%s)",
            ([*names, RUNTIME_EFFECTS_GATEWAY_READ],),
        )
        if grant_recorded:
            _ = conn.execute(
                "INSERT INTO schema_migrations (name) VALUES (%s)", (RUNTIME_EFFECTS_GATEWAY_READ,)
            )
        apply_pending_migrations(
            conn, machine_name=lambda: "test-runner", migrations_dir=root, home=root.parent
        )
        assert conn.execute("SELECT to_regclass('agent_runtime_streams')").fetchone() == (None,)
        assert conn.execute("SELECT to_regclass('agent_runtime_usage_receipts')").fetchone() == (
            None,
        )
        assert (RUNTIME_EFFECTS_GATEWAY_READ in applied_migration_names(conn)) is grant_recorded
        check_schema_version(conn, migrations_dir=root)
        old_floor = read_minimum_code_version(conn)
        minimum = raise_minimum(conn, observed=old_floor, minimum=old_floor + 1)
        with psycopg.connect(
            url, autocommit=True, application_name=f"meiva:test:v{old_floor}"
        ) as stale:
            assert stale.execute("SELECT 1").fetchone() == (1,)
            with pytest.raises(MigrationError, match="Drain stale"):
                require_drained_writers(conn, minimum=minimum, pooler_clients=())
            assert conn.execute(
                "SELECT pg_terminate_backend(%s, 1000)", (stale.info.backend_pid,)
            ).fetchone() == (True,)
        require_drained_writers(conn, minimum=minimum, pooler_clients=())
        ended: list[int] = []
        gate = ProcessDbGate(version=lambda: old_floor, process="test", end_process=ended.append)
        with pytest.raises(RuntimeError, match="Incompatible"):
            gate.observe_minimum(read_minimum_code_version(conn))
        assert len(ended) == 1
        timeline, *later_expansions = names
        apply_forward_sql(conn, markers[timeline], next(root.rglob(f"{timeline}.sql")))
        assert apply_pending_migrations(
            conn, machine_name=lambda: "test-runner", migrations_dir=root, home=root.parent
        ) == ([] if grant_recorded else [RUNTIME_EFFECTS_GATEWAY_READ])
        assert RUNTIME_EFFECTS_GATEWAY_READ in applied_migration_names(conn)
        for name in later_expansions:
            check_schema_version(conn, migrations_dir=root)
            sql_path = next(root.rglob(f"{name}.sql"))
            apply_forward_sql(conn, markers[name], sql_path)
        ensure_groups(
            conn,
            owner=conn.info.user,
            database=conn.info.dbname,
            groups=Groups(gateway=GATEWAY_GROUP, runner=RUNNER_GROUP),
        )
        assert conn.execute(
            "SELECT has_table_privilege('meiva_gateway', 'public.agent_runtime_effects', 'SELECT')"
        ).fetchone() == (True,)
        check_schema_version(conn, migrations_dir=root)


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


def test_agent_status_normalization_is_optional_and_preserves_visibility(
    db_conn: psycopg.Connection,
) -> None:
    markers = forward_by_name(FORWARD_MIGRATIONS)
    marker = markers[AGENT_STATUS_NORMALIZATION]
    visibility_name = "20261130T043400_agent-display-to-user"
    assert marker.dependencies == {visibility_name, RETIRE_LIFECYCLE_INTERVAL_TRIGGER}
    assert marker.compatible_release == "8ff7f242b82ac8ff172a3026a637f1d13b2463af"
    _ = db_conn.execute("ALTER TABLE agents_meta DROP COLUMN IF EXISTS display_to_user")
    _ = db_conn.execute("DELETE FROM schema_migrations WHERE name = %s", (visibility_name,))
    _ = db_conn.execute("INSERT INTO agents (id) VALUES (96101), (96102), (96103)")
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id, status) "
        "VALUES (96101, 'terminated'), (96102, 'idling'), (96103, 'running')"
    )
    _ = db_conn.execute("UPDATE agents_meta SET termination_source='user' WHERE id=96101")
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status) VALUES "
        "(96101, 'pre-kill backlog', 'chat', 'user', 'pending'), "
        "(96101, '', 'terminate', 'user', 'done')"
    )
    _ = db_conn.execute(
        "INSERT INTO user_settings(key) VALUES ('display.show_terminated'), ('display.show_agent_status'), "
        "('display.sidebar_view_mode'), ('display.sidebar_sort'), ('display.show_hidden_agents')"
    )
    applied_before = applied_migration_names(db_conn)
    _ = apply_pending_migrations(
        db_conn,
        machine_name=lambda: "test-runner",
        migrations_dir=MIGRATIONS_DIR,
        home=MIGRATIONS_DIR.parent,
    )
    assert applied_migration_names(db_conn) == applied_before
    assert db_conn.execute("SELECT status FROM agents_meta WHERE id=96101").fetchone() == (
        "terminated",
    )
    apply_forward_sql(
        db_conn, markers[visibility_name], next(MIGRATIONS_DIR.rglob(f"{visibility_name}.sql"))
    )
    _ = db_conn.execute("UPDATE agents_meta SET display_to_user = FALSE WHERE id = 96103")
    for name in (
        RETIRE_LIFECYCLE_INTERVAL_TRIGGER,
        AGENT_STATUS_NORMALIZATION,
        RETIRE_LEGACY_AGENT_SETTINGS,
    ):
        apply_forward_sql(db_conn, markers[name], next(MIGRATIONS_DIR.rglob(f"{name}.sql")))
    assert db_conn.execute(
        "SELECT COUNT(*) FROM agent_lifecycle_intervals WHERE agent_id=96101"
    ).fetchone() == (0,)
    assert db_conn.execute(
        "SELECT termination_source FROM agents_meta WHERE id=96101"
    ).fetchone() == (None,)
    assert db_conn.execute("SELECT key FROM user_settings").fetchall() == [
        ("display.show_hidden_agents",)
    ]
    check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
    assert db_conn.execute(
        "SELECT status, display_to_user FROM agents_meta WHERE id BETWEEN 96101 AND 96103 ORDER BY id"
    ).fetchall() == [("idling", False), ("idling", True), ("running", False)]
    assert db_conn.execute(
        "SELECT status, claimed_at, payload->>'consumed_without_execution' "
        "FROM inbound_messages WHERE agent_id=96101 AND content='pre-kill backlog'"
    ).fetchone() == ("done", None, "true")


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
