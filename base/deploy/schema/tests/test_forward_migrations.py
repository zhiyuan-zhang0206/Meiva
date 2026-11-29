from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import psycopg
import pytest

from base.deploy.schema.forward_markers import ConcurrentIndex, ForwardMigration
from base.deploy.schema.migration_history import PRE_RESET_SET, RESET_ANCHOR
from base.deploy.schema.migrations import (
    BASELINE_NAME,
    CodeBehindSchema,
    MigrationAuthorityMismatch,
    MigrationFailed,
    MigrationHistoryGap,
    applied_migration_names,
    apply_forward_migration,
    apply_pending_migrations,
    check_schema_version,
)
from base.deploy.schema.tests.migration_support import init_repo, set_table_to
from base.deploy.schema.tests.migration_support import (
    reset_schema_migrations_state as reset_schema_migrations_state,
)

_NAME = "20261130T120000_forward-test"
_BODY = "CREATE TABLE public.forward_fixture (id integer);"
_MARKER = ForwardMigration(
    _NAME,
    frozenset({BASELINE_NAME}),
    sha256(_BODY.encode()).hexdigest(),
    "a" * 40,
    "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
    "AND table_name = 'forward_fixture' AND column_name = 'id' AND data_type = 'integer')",
)


def _apply(
    conn: psycopg.Connection,
    path: Path,
    marker: ForwardMigration,
    checked: list[ForwardMigration],
) -> None:
    apply_forward_migration(
        conn,
        name=marker.name,
        machine_name=lambda: "gateway",
        migrations_dir=path,
        home=path,
        manifest=(marker,),
        require_fleet=checked.append,
    )


def test_forward_apply_is_explicit_and_old_compatible_checkout_keeps_marker(
    db_url: str, tmp_path: Path
) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    path = migrations / f"{_NAME}.sql"
    path.write_text(_BODY)
    init_repo(tmp_path)
    checked: list[ForwardMigration] = []
    with psycopg.connect(db_url, autocommit=True) as conn:
        try:
            check_schema_version(conn, migrations_dir=migrations, manifest=(_MARKER,))
            assert (
                apply_pending_migrations(
                    conn,
                    machine_name=lambda: "gateway",
                    migrations_dir=migrations,
                    home=tmp_path,
                    manifest=(_MARKER,),
                )
                == []
            )
            assert applied_migration_names(conn) == {BASELINE_NAME}
            _apply(conn, migrations, _MARKER, checked)
            _apply(conn, migrations, _MARKER, checked)
            assert checked == [_MARKER]

            path.unlink()
            check_schema_version(conn, migrations_dir=migrations, manifest=(_MARKER,))
            with pytest.raises(CodeBehindSchema, match=_NAME):
                check_schema_version(conn, migrations_dir=migrations)
            assert (
                apply_pending_migrations(
                    conn,
                    machine_name=lambda: "gateway",
                    migrations_dir=migrations,
                    home=tmp_path,
                    manifest=(_MARKER,),
                )
                == []
            )
            assert applied_migration_names(conn) == {BASELINE_NAME, _NAME}
        finally:
            _ = conn.execute("DROP TABLE IF EXISTS public.forward_fixture")


def test_transactional_forward_apply_keeps_unverified_ddl_and_marker_out(
    db_url: str, tmp_path: Path
) -> None:
    (tmp_path / f"{_NAME}.sql").write_text(_BODY)
    init_repo(tmp_path)
    with psycopg.connect(db_url, autocommit=True) as conn:
        with pytest.raises(MigrationFailed, match="Schema contract failed"):
            _apply(conn, tmp_path, replace(_MARKER, verify="SELECT false"), [])
        assert conn.execute("SELECT to_regclass('public.forward_fixture')").fetchone() == (None,)
        assert applied_migration_names(conn) == {BASELINE_NAME}


def test_forward_marker_survives_an_anchored_reset(db_url: str, tmp_path: Path) -> None:
    (tmp_path / f"{RESET_ANCHOR}.sql").write_text("SELECT 1;")
    init_repo(tmp_path)
    marker = replace(_MARKER, verify="SELECT true")
    with psycopg.connect(db_url, autocommit=True) as conn:
        set_table_to(conn, "set", [BASELINE_NAME, *PRE_RESET_SET, _NAME])
        assert apply_pending_migrations(
            conn,
            machine_name=lambda: "gateway",
            migrations_dir=tmp_path,
            home=tmp_path,
            manifest=(marker,),
        ) == [RESET_ANCHOR]
        assert applied_migration_names(conn) == {BASELINE_NAME, RESET_ANCHOR, _NAME}
        with pytest.raises(MigrationHistoryGap, match="requires"):
            check_schema_version(
                conn,
                migrations_dir=tmp_path,
                manifest=(replace(marker, dependencies=PRE_RESET_SET),),
            )
        with pytest.raises(MigrationFailed, match=_NAME):
            check_schema_version(
                conn, migrations_dir=tmp_path, manifest=(replace(marker, verify="SELECT false"),)
            )


def test_unauthorized_forward_apply_never_probes_or_writes(db_url: str, tmp_path: Path) -> None:
    (tmp_path / f"{_NAME}.sql").write_text(_BODY)
    init_repo(tmp_path)
    checked: list[ForwardMigration] = []
    with psycopg.connect(db_url, autocommit=True) as conn:
        _ = conn.execute(
            "INSERT INTO machine_units (machine_name, home, serve_gateway) "
            "VALUES ('owner', '/different-home', true)"
        )
        try:
            with pytest.raises(MigrationAuthorityMismatch):
                _apply(conn, tmp_path, _MARKER, checked)
            assert checked == []
            assert applied_migration_names(conn) == {BASELINE_NAME}
        finally:
            _ = conn.execute("DELETE FROM machine_units WHERE machine_name = 'owner'")


def test_concurrent_index_retries_invalid_definition_match_and_refuses_conflicts(
    db_url: str, tmp_path: Path
) -> None:
    statement = "CREATE UNIQUE INDEX CONCURRENTLY forward_idx ON public.forward_fixture (id)"
    marker = replace(
        _MARKER,
        sql_sha256=sha256(statement.encode()).hexdigest(),
        index=ConcurrentIndex(
            "public",
            "forward_idx",
            "CREATE UNIQUE INDEX forward_idx ON public.forward_fixture USING btree (id)",
            lock_timeout_ms=1000,
        ),
    )
    (tmp_path / f"{_NAME}.sql").write_text(statement)
    init_repo(tmp_path)
    with psycopg.connect(db_url, autocommit=True) as conn:
        _ = conn.execute(_BODY)
        try:
            _ = conn.execute("CREATE INDEX forward_idx ON public.forward_fixture (id)")
            with pytest.raises(MigrationFailed, match="Conflicting definition"):
                _apply(conn, tmp_path, marker, [])
            assert applied_migration_names(conn) == {BASELINE_NAME}
            _ = conn.execute("DROP INDEX public.forward_idx")
            _ = conn.execute("INSERT INTO public.forward_fixture VALUES (1), (1)")
            with pytest.raises(MigrationFailed, match="duplicate"):
                _apply(conn, tmp_path, marker, [])
            assert conn.execute(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = 'public.forward_idx'::regclass"
            ).fetchone() == (False,)
            assert applied_migration_names(conn) == {BASELINE_NAME}
            _ = conn.execute("DELETE FROM public.forward_fixture")
            _apply(conn, tmp_path, marker, [])
            check_schema_version(conn, migrations_dir=tmp_path, manifest=(marker,))
            assert applied_migration_names(conn) == {BASELINE_NAME, _NAME}
        finally:
            _ = conn.execute("DROP TABLE public.forward_fixture")
