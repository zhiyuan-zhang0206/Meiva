import psycopg
import pytest

from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import (
    FORWARD_MIGRATIONS,
    RUNTIME_PUBLICATION_FEED_INDEX,
    RUNTIME_PUBLICATION_REFERENCE,
    RUNTIME_TIMELINE_INDEX,
    RUNTIME_USAGE_RECEIPTS,
)
from base.deploy.schema.migration_errors import MigrationFailed
from base.deploy.schema.migration_layout import MIGRATIONS_DIR, list_migration_files
from base.deploy.schema.migrations import (
    applied_migration_names,
    apply_pending_migrations,
    check_schema_version,
)


def test_record_bindings_are_an_optional_forward_expansion(db_conn: psycopg.Connection) -> None:
    marker = next(m for m in FORWARD_MIGRATIONS if m.name.endswith("_runtime-record-bindings"))
    assert marker.compatible_release == "8ff7f242b82ac8ff172a3026a637f1d13b2463af"
    assert marker.name in applied_migration_names(db_conn)
    db_conn.execute("DROP TABLE agent_runtime_usage_receipts")
    db_conn.execute("DROP FUNCTION guard_runtime_usage_receipt()")
    db_conn.execute(
        "DROP TABLE agent_runtime_streams, agent_runtime_events, agent_runtime_legacy_aliases, "
        "agent_runtime_import_proofs, agent_runtime_effect_cursors, agent_runtime_effects CASCADE"
    )
    db_conn.execute("ALTER TABLE agent_publications DROP COLUMN runtime_source_key")
    db_conn.execute(
        "DELETE FROM schema_migrations WHERE name=ANY(%s)",
        (
            [
                RUNTIME_TIMELINE_INDEX,
                RUNTIME_PUBLICATION_REFERENCE,
                RUNTIME_PUBLICATION_FEED_INDEX,
                RUNTIME_USAGE_RECEIPTS,
                "20261204T125900_runtime-record-usage-pending",
            ],
        ),
    )
    _ = db_conn.execute(
        "DROP TABLE public.runtime_record_usage_pending, public.runtime_record_refresh_intents, "
        "public.runtime_source_facts, public.runtime_source_seals, "
        "public.runtime_source_watermarks, public.runtime_record_bindings"
    )
    _ = db_conn.execute("DELETE FROM schema_migrations WHERE name = %s", (marker.name,))

    _ = apply_pending_migrations(
        db_conn,
        machine_name=lambda: "test-runner",
        migrations_dir=MIGRATIONS_DIR,
        home=MIGRATIONS_DIR.parent,
    )
    check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
    assert marker.name not in applied_migration_names(db_conn)
    assert db_conn.execute("SELECT to_regclass('public.runtime_record_bindings')").fetchone() == (
        None,
    )

    migration = dict(list_migration_files(migrations_dir=MIGRATIONS_DIR))[marker.name]
    apply_forward_sql(db_conn, marker, migration)
    check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
    assert marker.name in applied_migration_names(db_conn)

    _ = db_conn.execute("DROP INDEX public.runtime_record_bindings_interest_idx")
    with pytest.raises(MigrationFailed, match=f"Schema contract failed.*{marker.name}"):
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
