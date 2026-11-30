from dataclasses import replace
from typing import LiteralString, cast

import psycopg
import pytest

from base.db.code_version_gate import ProcessDbGate, read_minimum_code_version
from base.deploy.schema.forward_apply import apply_forward_sql, verify_forward_contract
from base.deploy.schema.forward_fence import raise_minimum, require_drained_writers
from base.deploy.schema.forward_markers import (
    FORWARD_MIGRATIONS,
    RUNTIME_PUBLICATION_FEED_INDEX,
    RUNTIME_PUBLICATION_REFERENCE,
    RUNTIME_TIMELINE_INDEX,
    forward_by_name,
)
from base.deploy.schema.migration_errors import MigrationError, MigrationFailed
from base.deploy.schema.migration_layout import MIGRATIONS_DIR
from base.deploy.schema.migrations import apply_pending_migrations, check_schema_version
from base.deploy.schema.tests.migration_support import SCHEMA_SQL, throwaway_database


def test_e_recognizes_index_and_refuses_to_apply_unpinned_marker(
    db_conn: psycopg.Connection,
) -> None:
    markers = forward_by_name(FORWARD_MIGRATIONS)
    for name in (
        RUNTIME_TIMELINE_INDEX,
        RUNTIME_PUBLICATION_REFERENCE,
        RUNTIME_PUBLICATION_FEED_INDEX,
    ):
        marker = markers[name]
        assert marker.compatible_release is None
        verify_forward_contract(db_conn, marker)
    with pytest.raises(MigrationFailed):
        verify_forward_contract(
            db_conn, replace(markers[RUNTIME_TIMELINE_INDEX], verify="SELECT false")
        )


def test_ordinary_upgrade_skips_timeline_and_expand_preserves_old_publications(
    db_url: str,
) -> None:
    _ = db_url
    root = MIGRATIONS_DIR
    names = (RUNTIME_TIMELINE_INDEX, RUNTIME_PUBLICATION_REFERENCE, RUNTIME_PUBLICATION_FEED_INDEX)
    markers = forward_by_name(FORWARD_MIGRATIONS)
    with (
        throwaway_database("timeline_forward") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _ = conn.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        conn.execute("DROP INDEX IF EXISTS agent_publications_visible_by_agent")
        conn.execute("ALTER TABLE agent_publications DROP COLUMN runtime_source_key")
        conn.execute(
            "DROP TABLE agent_runtime_streams, agent_runtime_events, agent_runtime_legacy_aliases, "
            "agent_runtime_import_proofs, agent_runtime_effect_cursors, agent_runtime_effects CASCADE"
        )
        conn.execute("DELETE FROM schema_migrations WHERE name=ANY(%s)", (list(names),))
        apply_pending_migrations(
            conn, machine_name=lambda: "test-runner", migrations_dir=root, home=root.parent
        )
        assert conn.execute("SELECT to_regclass('agent_runtime_streams')").fetchone() == (None,)
        check_schema_version(conn, migrations_dir=root)
        old_floor = read_minimum_code_version(conn)
        minimum = raise_minimum(conn, observed=old_floor, minimum=old_floor + 1)
        with psycopg.connect(url, application_name=f"meiva:test:v{old_floor}") as stale:
            assert stale.execute("SELECT 1").fetchone() == (1,)
            with pytest.raises(MigrationError, match="Drain stale"):
                require_drained_writers(conn, minimum=minimum, pooler_clients=())
        require_drained_writers(conn, minimum=minimum, pooler_clients=())
        ended: list[int] = []
        gate = ProcessDbGate(version=lambda: old_floor, process="test", end_process=ended.append)
        with pytest.raises(RuntimeError, match="Incompatible"):
            gate.observe_minimum(read_minimum_code_version(conn))
        assert len(ended) == 1
        for name in names:
            sql_path = next(root.rglob(f"{name}.sql"))
            apply_forward_sql(conn, markers[name], sql_path)
            verify_forward_contract(conn, markers[name])
        check_schema_version(conn, migrations_dir=root)
