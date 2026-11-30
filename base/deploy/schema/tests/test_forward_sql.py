from hashlib import sha256
from pathlib import Path

import psycopg
import pytest

from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import ConcurrentIndex, ForwardMigration
from base.deploy.schema.migration_errors import MigrationFailed
from base.deploy.schema.migrations import BASELINE_NAME, applied_migration_names


@pytest.mark.parametrize("command", [b"COMMIT", b"END /* transaction */", b"ROLLBACK"])
def test_transaction_control_rejects_batch_without_persisting_ddl_or_marker(
    db_url: str, tmp_path: Path, command: bytes
) -> None:
    body = b"CREATE TABLE public.forward_tx_fixture (id integer); " + command + b";"
    path = tmp_path / "migration.sql"
    _ = path.write_bytes(body)
    marker = ForwardMigration(
        "20261130T120001_forward-sql",
        frozenset({BASELINE_NAME}),
        sha256(body).hexdigest(),
        None,
        "SELECT false",
    )
    with psycopg.connect(db_url, autocommit=True) as conn:
        try:
            with pytest.raises(MigrationFailed, match="transaction"):
                apply_forward_sql(conn, marker, path)
            assert conn.execute("SELECT to_regclass('public.forward_tx_fixture')").fetchone() == (
                None,
            )
            assert marker.name not in applied_migration_names(conn)
        finally:
            _ = conn.execute("DROP TABLE IF EXISTS public.forward_tx_fixture")


def test_index_sql_rejects_multiple_statements_before_any_ddl(db_url: str, tmp_path: Path) -> None:
    definition = "CREATE INDEX forward_sql_idx ON public.forward_index_fixture USING btree (id)"
    body = (
        b"CREATE TABLE public.forward_extra_fixture (id integer); "
        b"CREATE INDEX CONCURRENTLY forward_sql_idx ON public.forward_index_fixture USING btree (id)"
    )
    path = tmp_path / "migration.sql"
    _ = path.write_bytes(body)
    marker = ForwardMigration(
        "20261130T120002_forward-sql",
        frozenset({BASELINE_NAME}),
        sha256(body).hexdigest(),
        None,
        "SELECT true",
        ConcurrentIndex("public", "forward_sql_idx", definition, 1000),
    )
    with psycopg.connect(db_url, autocommit=True) as conn:
        _ = conn.execute("CREATE TABLE public.forward_index_fixture (id integer)")
        try:
            with pytest.raises(MigrationFailed, match="one declared CREATE INDEX CONCURRENTLY"):
                apply_forward_sql(conn, marker, path)
            assert conn.execute(
                "SELECT to_regclass('public.forward_sql_idx'), "
                "to_regclass('public.forward_extra_fixture')"
            ).fetchone() == (None, None)
            assert marker.name not in applied_migration_names(conn)
        finally:
            _ = conn.execute(
                "DROP TABLE IF EXISTS public.forward_index_fixture, public.forward_extra_fixture"
            )


@pytest.mark.parametrize(
    "override",
    [b"SET LOCAL lock_timeout = '0ms';", b"SET LOCAL lock_timeout = '2s';", b"RESET ALL;"],
)
def test_forward_batch_rejects_unsafe_lock_timeouts(
    db_url: str, tmp_path: Path, override: bytes
) -> None:
    body = override + b"\nCREATE TABLE public.forward_lock_fixture (id integer);"
    path = tmp_path / "migration.sql"
    _ = path.write_bytes(body)
    marker = ForwardMigration(
        "20261130T120003_forward-sql",
        frozenset({BASELINE_NAME}),
        sha256(body).hexdigest(),
        None,
        "SELECT true",
    )
    with psycopg.connect(db_url, autocommit=True) as conn:
        with pytest.raises(MigrationFailed, match="lock timeout"):
            apply_forward_sql(conn, marker, path)
        assert conn.execute("SELECT to_regclass('public.forward_lock_fixture')").fetchone() == (
            None,
        )
        assert marker.name not in applied_migration_names(conn)
