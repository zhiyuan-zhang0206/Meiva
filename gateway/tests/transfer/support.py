# meiva:link gateway/agents/docs/agent-transfer.md

from collections.abc import Generator

import psycopg
import pytest

from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import (
    FORWARD_MIGRATIONS,
    RUNTIME_TRANSFER_MARKER,
    forward_by_name,
)
from base.deploy.schema.migration_layout import MIGRATIONS_DIR, list_migration_files


@pytest.fixture
def expanded_transfer_schema(db_conn: psycopg.Connection) -> Generator[None]:
    assert db_conn.info.server_version // 10_000 == 17
    marker = forward_by_name(FORWARD_MIGRATIONS)[RUNTIME_TRANSFER_MARKER]
    files = dict(list_migration_files(migrations_dir=MIGRATIONS_DIR))
    db_conn.commit()
    apply_forward_sql(db_conn, marker, files[marker.name])
    try:
        yield
    finally:
        db_conn.rollback()
        with db_conn.transaction():
            _ = db_conn.execute("DROP TRIGGER guard_runtime_transfer_placement ON agents_meta")
            _ = db_conn.execute("DROP FUNCTION guard_runtime_transfer_placement()")
            _ = db_conn.execute("DROP TABLE runtime_transfer_results")
            _ = db_conn.execute(
                "ALTER TABLE agents_meta DROP COLUMN transfer_revision, "
                "DROP COLUMN workspace_generation"
            )
            _ = db_conn.execute("DELETE FROM schema_migrations WHERE name = %s", (marker.name,))
