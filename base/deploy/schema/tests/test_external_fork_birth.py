from __future__ import annotations

import psycopg
import pytest
from psycopg import sql

from base.cluster.machine import MachineIdentityReader
from base.db.rows import IdRow, query_one
from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import EXTERNAL_FORK_BIRTH, FORWARD_MIGRATIONS
from base.deploy.schema.migration_errors import CodeBehindSchema
from base.deploy.schema.migration_layout import MIGRATIONS_DIR, list_migration_files
from base.deploy.schema.migrations import (
    applied_migration_names,
    apply_pending_migrations,
    check_schema_version,
)
from base.paths.home import resolve_meiva_home


def test_old_schema_defers_external_birth_and_expansion_preserves_pairs(
    db_conn: psycopg.Connection, machine_identity: MachineIdentityReader
) -> None:
    migration = next(entry for entry in FORWARD_MIGRATIONS if entry.name == EXTERNAL_FORK_BIRTH)
    path = dict(list_migration_files(migrations_dir=MIGRATIONS_DIR))[migration.name]
    db_conn.commit()
    with db_conn.transaction(force_rollback=True):
        _ = db_conn.execute(
            "ALTER TABLE agents_meta DROP CONSTRAINT agents_meta_fork_source_check, "
            "DROP COLUMN fork_source_kind, DROP COLUMN fork_source_harness, "
            "DROP COLUMN fork_source_machine, DROP COLUMN fork_source_locator, "
            "DROP COLUMN fork_clone_op_id, "
            "ADD CONSTRAINT agents_meta_fork_pair_check CHECK "
            "((fork_source_agent_id IS NULL) = (fork_source_checkpoint_id IS NULL))"
        )
        _ = db_conn.execute("DELETE FROM schema_migrations WHERE name=%s", (migration.name,))
        _ = db_conn.execute("INSERT INTO agents (id) VALUES (916001), (916002)")
        _ = db_conn.execute(
            "INSERT INTO agents_meta (id, spawner, born_spawner, status, machine, harness, "
            "fork_source_agent_id, fork_source_checkpoint_id) VALUES "
            "(916001, 'user', 'user', 'idling', 'local-test', 'codex', NULL, NULL), "
            "(916002, 'agent:916001', 'agent:916001', 'idling', 'local-test', 'codex', 916001, 'old-checkpoint')"
        )
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
        assert migration.name not in apply_pending_migrations(
            db_conn,
            machine_name=machine_identity.name,
            migrations_dir=MIGRATIONS_DIR,
            home=resolve_meiva_home(),
        )
        assert migration.name not in applied_migration_names(db_conn)
        apply_forward_sql(db_conn, migration, path)
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
        assert migration.name in applied_migration_names(db_conn)
        assert db_conn.execute(
            "SELECT fork_source_agent_id, fork_source_checkpoint_id, fork_source_kind "
            "FROM agents_meta WHERE id=916002"
        ).fetchone() == (916001, "old-checkpoint", None)
        with pytest.raises(psycopg.errors.CheckViolation), db_conn.transaction():
            _ = db_conn.execute(
                "UPDATE agents_meta SET fork_source_kind='external', fork_source_checkpoint_id=NULL, "
                "fork_source_machine='local-test', fork_source_locator='provider-session', "
                "fork_clone_op_id=gen_random_uuid() WHERE id=916002"
            )


@pytest.mark.parametrize(
    ("name", "table"),
    [
        ("20261204T135300_runtime-harness-session-facts", "runtime_harness_session_facts"),
        ("20261204T125900_runtime-record-usage-pending", "runtime_record_usage_pending"),
    ],
)
def test_runtime_forward_markers_keep_the_compatibility_release_startable(
    db_conn: psycopg.Connection,
    machine_identity: MachineIdentityReader,
    name: str,
    table: str,
) -> None:
    marker = next(entry for entry in FORWARD_MIGRATIONS if entry.name == name)
    path = dict(list_migration_files(migrations_dir=MIGRATIONS_DIR))[name]
    db_conn.commit()
    with db_conn.transaction(force_rollback=True):
        _ = db_conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))
        _ = db_conn.execute("DELETE FROM schema_migrations WHERE name=%s", (name,))
        if table == "runtime_harness_session_facts":
            _ = db_conn.execute("DELETE FROM schema_migrations WHERE name=%s", (_RESUME_RELEASE,))

        agent = query_one(db_conn, IdRow, "INSERT INTO agents DEFAULT VALUES RETURNING id")
        assert agent is not None
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,switched_by) "
            "VALUES (%s,0,'codex','older-thread','birth')",
            (agent.id,),
        )

        assert name not in apply_pending_migrations(
            db_conn,
            machine_name=machine_identity.name,
            migrations_dir=MIGRATIONS_DIR,
            home=resolve_meiva_home(),
        )
        assert db_conn.execute("SELECT to_regclass(%s)", (f"public.{table}",)).fetchone() == (None,)
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)

        apply_forward_sql(db_conn, marker, path)
        assert name in applied_migration_names(db_conn)
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
        assert db_conn.execute(
            "SELECT seq,session_id FROM agent_harness_epochs WHERE agent_id=%s", (agent.id,)
        ).fetchall() == [(0, "older-thread")]
        assert db_conn.execute(
            sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
        ).fetchone() == (0,)

        unknown = "20261204T135301_unknown-runtime-schema-fixture"
        _ = db_conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (unknown,))
        with pytest.raises(CodeBehindSchema, match=unknown):
            check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)


_RESUME_RELEASE = "20261204T143800_runtime-harness-resume-release"


def test_resume_release_expansion_preserves_compatibility_and_prior_facts(
    db_conn: psycopg.Connection,
) -> None:
    db_conn.commit()
    with db_conn.transaction(force_rollback=True):
        paths = dict(list_migration_files(migrations_dir=MIGRATIONS_DIR))
        facts = next(
            entry
            for entry in FORWARD_MIGRATIONS
            if entry.name.endswith("_runtime-harness-session-facts")
        )
        release = next(entry for entry in FORWARD_MIGRATIONS if entry.name == _RESUME_RELEASE)
        if facts.name not in applied_migration_names(db_conn):
            apply_forward_sql(db_conn, facts, paths[facts.name])
        _ = db_conn.execute(
            "ALTER TABLE runtime_harness_session_facts DROP COLUMN IF EXISTS released_at"
        )
        _ = db_conn.execute("DELETE FROM schema_migrations WHERE name=%s", (_RESUME_RELEASE,))
        agent = query_one(db_conn, IdRow, "INSERT INTO agents DEFAULT VALUES RETURNING id")
        assert agent is not None
        _ = db_conn.execute(
            "INSERT INTO runtime_harness_session_facts (agent_id,harness,session_id,blocked_epoch) "
            "VALUES (%s,'codex','old-thread',0)",
            (agent.id,),
        )
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
        apply_forward_sql(db_conn, release, paths[release.name])
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
        assert db_conn.execute(
            "SELECT blocked_epoch,released_at FROM runtime_harness_session_facts WHERE agent_id=%s",
            (agent.id,),
        ).fetchall() == [(0, None)]
