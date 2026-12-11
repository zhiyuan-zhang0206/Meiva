from hashlib import sha256
from pathlib import Path

import psycopg
import pytest

from base.db.code_version_gate import APPLICATION_LOCK_LABEL_SQL
from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_fence import require_drained_writers
from base.deploy.schema.forward_markers import ConcurrentIndex, ForwardMigration
from base.deploy.schema.migration_errors import MigrationError, MigrationFailed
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


@pytest.mark.parametrize("process", ["agent_host", "a" * 42])
async def test_forward_fence_accepts_the_maximum_agent_lock_tag(db_url: str, process: str) -> None:
    label = f"9223372036854775807:{test_forward_fence_accepts_the_maximum_agent_lock_tag.__name__}"
    prefix = f"meiva:{process}:v10000000"
    async with (
        await psycopg.AsyncConnection.connect(db_url, application_name=prefix) as writer,
        writer.transaction(),
    ):
        _ = await writer.execute("SELECT " + APPLICATION_LOCK_LABEL_SQL, (label,))
        shown = await (await writer.execute("SHOW application_name")).fetchone()
        assert shown is not None and isinstance(shown[0], str)
        suffix = f" lock={label}"
        budget = 63 - len(prefix)
        assert shown[0] == prefix + (suffix[:budget] if budget >= len(" lock=") else "")
        with psycopg.connect(db_url, autocommit=True) as observer:
            require_drained_writers(observer, minimum=10000000, pooler_clients=())
            with pytest.raises(MigrationError, match="stale or unverified"):
                require_drained_writers(observer, minimum=10000001, pooler_clients=())
