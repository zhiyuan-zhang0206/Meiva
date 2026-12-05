from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any

import psycopg
import pytest

from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config import settings
from base.db.code_version_gate import ProcessDbGate
from base.deploy.schema.migration_layout import MIGRATIONS_DIR
from base.deploy.schema.migrations import (
    BASELINE_NAME,
    CodeBehindSchema,
    MigrationAuthorityMismatch,
    MigrationFailed,
    MigrationLayoutError,
    SchemaVersionMismatch,
    applied_migration_names,
    apply_pending_migrations,
    check_schema_version,
    list_migration_files,
    required_migration_set,
    schema_migration_sets,
    schema_mutation_lock,
)
from base.deploy.schema.tests.migration_support import (
    SYN,
    SYN2,
    init_repo,
    set_table_to,
    throwaway_database,
    try_lock_from_other_conn,
)
from base.deploy.schema.tests.migration_support import (
    reset_schema_migrations_state as reset_schema_migrations_state,
)
from base.paths.home import resolve_meiva_home


def test_required_set_is_just_baseline_with_empty_migrations(tmp_path: Path) -> None:
    init_repo(tmp_path)
    assert required_migration_set(migrations_dir=tmp_path) == {BASELINE_NAME}


def test_list_migration_files_empty_is_valid(tmp_path: Path) -> None:
    init_repo(tmp_path)
    assert list_migration_files(migrations_dir=tmp_path) == []


def test_applied_migration_names_reads_the_set(db_conn: psycopg.Connection) -> None:
    assert applied_migration_names(db_conn) == {BASELINE_NAME}


def test_check_passes_when_aligned(db_conn: psycopg.Connection, tmp_path: Path) -> None:
    init_repo(tmp_path)
    check_schema_version(db_conn, migrations_dir=tmp_path)


def test_check_raises_when_db_behind(db_conn: psycopg.Connection) -> None:
    set_table_to(db_conn, "set", [])
    with pytest.raises(SchemaVersionMismatch) as ei:
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
    assert BASELINE_NAME in str(ei.value)


def test_check_raises_when_code_behind(db_conn: psycopg.Connection) -> None:
    set_table_to(db_conn, "set", [BASELINE_NAME, SYN])
    with pytest.raises(CodeBehindSchema) as ei:
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
    assert SYN in str(ei.value)


@pytest.mark.parametrize("proof", [False, None, True])
def test_unknown_migration_needs_an_explicit_rollback_safety_proof(
    db_conn: psycopg.Connection,
    tmp_path: Path,
    machine_identity: MachineIdentityReader,
    proof: bool | None,
) -> None:
    init_repo(tmp_path)
    _ = db_conn.execute("ALTER TABLE schema_migrations ADD COLUMN rollback_safe boolean")
    _ = db_conn.execute(
        "INSERT INTO schema_migrations (name, rollback_safe) VALUES (%s, %s)", (SYN, proof)
    )

    def pending() -> list[str]:
        return apply_pending_migrations(
            db_conn,
            machine_name=machine_identity.name,
            migrations_dir=tmp_path,
            home=tmp_path,
        )

    required, applied = schema_migration_sets(db_conn, migrations_dir=tmp_path)
    assert required == {BASELINE_NAME}
    assert applied_migration_names(db_conn) == {BASELINE_NAME, SYN}
    if proof is True:
        assert applied == required
        check_schema_version(db_conn, migrations_dir=tmp_path)
        assert pending() == []
        assert applied_migration_names(db_conn) == {BASELINE_NAME, SYN}

        _ = db_conn.execute("DELETE FROM schema_migrations WHERE name = %s", (BASELINE_NAME,))
        with pytest.raises(SchemaVersionMismatch, match=BASELINE_NAME):
            check_schema_version(db_conn, migrations_dir=tmp_path)
    else:
        assert applied - required == {SYN}
        with pytest.raises(CodeBehindSchema, match=SYN):
            check_schema_version(db_conn, migrations_dir=tmp_path)
        with pytest.raises(CodeBehindSchema, match=SYN):
            pending()


def test_planner_reads_proofs_and_minimum_from_one_snapshot(
    db_conn: psycopg.Connection,
    tmp_path: Path,
    machine_identity: MachineIdentityReader,
) -> None:
    _ = db_conn
    init_repo(tmp_path)
    with (
        throwaway_database("planner_snapshot") as url,
        psycopg.connect(url, autocommit=True) as writer,
        psycopg.connect(url, autocommit=True) as reader,
    ):
        _ = writer.execute("""
            CREATE TABLE ledger (name text PRIMARY KEY, rollback_safe boolean);
            CREATE TABLE deployment_state (id integer PRIMARY KEY, min_code_version bigint);
            INSERT INTO deployment_state (id, min_code_version) VALUES (1, 0);
            CREATE FUNCTION ledger_proof(proof boolean) RETURNS boolean LANGUAGE plpgsql AS $$
            BEGIN
                RAISE NOTICE 'ledger snapshot established';
                RETURN proof;
            END $$;
            CREATE VIEW schema_migrations AS SELECT name, ledger_proof(rollback_safe)
                AS rollback_safe FROM ledger;
            """)
        _ = writer.execute("INSERT INTO ledger (name) VALUES (%s)", (BASELINE_NAME,))
        versions: list[int] = []
        wrote = False

        def publish_after_ledger_snapshot(notice: psycopg.errors.Diagnostic) -> None:
            nonlocal wrote
            if notice.message_primary != "ledger snapshot established" or wrote:
                return
            with writer.transaction():
                _ = writer.execute(
                    "INSERT INTO ledger (name, rollback_safe) VALUES (%s, false)", (SYN,)
                )
                _ = writer.execute("UPDATE deployment_state SET min_code_version = 1")
            wrote = True

        reader.add_notice_handler(publish_after_ledger_snapshot)
        gate = ProcessDbGate(version=lambda: 0, process="test", end_process=versions.append)

        assert (
            apply_pending_migrations(
                reader,
                machine_name=machine_identity.name,
                migrations_dir=tmp_path,
                home=tmp_path,
                gate=gate,
            )
            == []
        )
        assert wrote
        assert versions == []

        assert reader.execute(
            "SELECT min_code_version FROM deployment_state WHERE id = 1"
        ).fetchone() == (1,)
        with pytest.raises(CodeBehindSchema, match=SYN):
            check_schema_version(reader, migrations_dir=tmp_path)


@pytest.mark.parametrize("case", ["valid", "changed", "invalid-sql"])
def test_ordinary_migration_binds_a_rollback_proof_to_the_transaction(
    db_conn: psycopg.Connection,
    tmp_path: Path,
    machine_identity: MachineIdentityReader,
    case: str,
) -> None:
    _ = db_conn.execute("ALTER TABLE schema_migrations ADD COLUMN rollback_safe boolean")
    body = "CREATE TABLE rollback_proof_fixture (id bigint);"
    sql = tmp_path / f"{SYN}.sql"
    sql.write_text(body if case != "invalid-sql" else body + "SELECT unknown_column;")
    proof = sha256(sql.read_bytes()).hexdigest()
    init_repo(tmp_path)
    if case == "changed":
        sql.write_text(body + "DROP TABLE rollback_proof_fixture;")

    def apply() -> list[str]:
        return apply_pending_migrations(
            db_conn,
            machine_name=machine_identity.name,
            migrations_dir=tmp_path,
            home=tmp_path,
            rollback_proofs={SYN: proof},
        )

    if case == "valid":
        assert apply() == [SYN]
        assert apply() == []
        assert db_conn.execute(
            "SELECT rollback_safe FROM schema_migrations WHERE name = %s", (SYN,)
        ).fetchone() == (True,)
        return

    if case == "changed":
        with pytest.raises(MigrationLayoutError, match="SQL digest"):
            apply()
    else:
        with pytest.raises(MigrationFailed, match="unknown_column"):
            apply()
    assert SYN not in applied_migration_names(db_conn)
    assert db_conn.execute("SELECT to_regclass('rollback_proof_fixture')").fetchone() == (None,)


def test_apply_pending_nothing_when_baselined(
    db_conn: psycopg.Connection,
    tmp_path: Path,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    _ = db_conn
    init_repo(tmp_path)
    with psycopg.connect(settings.data_plane.db_url) as fresh:
        assert (
            apply_pending_migrations(
                fresh,
                machine_name=machine_identity.name,
                migrations_dir=tmp_path,
                home=resolve_meiva_home(),
            )
            == []
        )


def test_apply_pending_applies_post_baseline(
    db_conn: psycopg.Connection,
    tmp_path: Path,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    _ = db_conn
    hour = tmp_path / "2999/12/31/23"
    hour.mkdir(parents=True)
    (hour / f"{SYN}.sql").write_text("CREATE TABLE syn_t (id int);")
    init_repo(tmp_path)
    try:
        with psycopg.connect(settings.data_plane.db_url) as fresh:
            assert apply_pending_migrations(
                fresh,
                machine_name=machine_identity.name,
                migrations_dir=tmp_path,
                home=resolve_meiva_home(),
            ) == [SYN]
        with psycopg.connect(settings.data_plane.db_url, autocommit=True) as v, v.cursor() as cur:
            cur.execute("SELECT name FROM schema_migrations ORDER BY name")
            assert cur.fetchall() == [(BASELINE_NAME,), (SYN,)]
            cur.execute("SELECT to_regclass('syn_t')")
            row = cur.fetchone()
            assert row is not None and row[0] is not None
        with psycopg.connect(settings.data_plane.db_url) as again:
            assert (
                apply_pending_migrations(
                    again,
                    machine_name=machine_identity.name,
                    migrations_dir=tmp_path,
                    home=resolve_meiva_home(),
                )
                == []
            )
    finally:
        with psycopg.connect(settings.data_plane.db_url, autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS syn_t")


def test_untracked_migration_is_skipped_and_warned(
    db_conn: psycopg.Connection,
    tmp_path: Path,
    loguru_records: list[dict[str, Any]],
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    _ = db_conn
    (tmp_path / f"{SYN}.sql").write_text("CREATE TABLE syn_ok_t (id int);")
    init_repo(tmp_path)
    rogue = "29991231T235958_synthetic-rogue"
    (tmp_path / f"{rogue}.sql").write_text("CREATE TABLE syn_rogue_t (id int);")
    try:
        with psycopg.connect(settings.data_plane.db_url) as fresh:
            assert apply_pending_migrations(
                fresh,
                machine_name=machine_identity.name,
                migrations_dir=tmp_path,
                home=resolve_meiva_home(),
            ) == [SYN]
        with psycopg.connect(settings.data_plane.db_url, autocommit=True) as c:
            row = c.execute("SELECT to_regclass('syn_rogue_t')").fetchone()
            assert row is None or row[0] is None
            row = c.execute("SELECT to_regclass('syn_ok_t')").fetchone()
            assert row is not None and row[0] is not None
        assert any("untracked" in r["message"] and rogue in r["message"] for r in loguru_records), (
            "the skip must be loud"
        )
    finally:
        with psycopg.connect(settings.data_plane.db_url, autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS syn_ok_t")
            c.execute("DROP TABLE IF EXISTS syn_rogue_t")


def test_untracked_file_excluded_from_required_set(tmp_path: Path) -> None:
    (tmp_path / f"{SYN}.sql").write_text("-- noop")
    init_repo(tmp_path)
    (tmp_path / f"{SYN2}.sql").write_text("-- noop")
    assert required_migration_set(migrations_dir=tmp_path) == {BASELINE_NAME, SYN}


def test_untracked_malformed_name_is_skipped_not_fatal(tmp_path: Path) -> None:
    (tmp_path / f"{SYN}.sql").write_text("-- noop")
    init_repo(tmp_path)
    (tmp_path / "0001_legacy.sql").write_text("-- noop")
    assert [n for n, _ in list_migration_files(migrations_dir=tmp_path)] == [SYN]


def test_non_git_dir_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(MigrationLayoutError, match="git worktree"):
        list_migration_files(migrations_dir=tmp_path)


def test_apply_multi_statement_migration_over_prepared_conn(
    db_conn: None,
    tmp_path: Path,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    (tmp_path / f"{SYN}.sql").write_text(
        "CREATE TABLE mstest_t (id int, note text);\nINSERT INTO mstest_t (id, note) VALUES (1, 'ok');"
    )
    init_repo(tmp_path)

    with psycopg.connect(settings.data_plane.db_url, prepare_threshold=0) as conn:
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS mstest_t")
        conn.commit()
        applied = apply_pending_migrations(
            conn,
            machine_name=machine_identity.name,
            migrations_dir=tmp_path,
            home=resolve_meiva_home(),
        )
        assert SYN in applied
        with conn.cursor() as cur:
            cur.execute("SELECT id, note FROM mstest_t")
            assert cur.fetchone() == (1, "ok")
        with conn.cursor() as cur:
            cur.execute("DROP TABLE mstest_t")
        conn.commit()


def test_schema_mutation_lock_is_exclusive(db_conn: psycopg.Connection) -> None:
    assert try_lock_from_other_conn() is True
    with schema_mutation_lock(db_conn):
        assert try_lock_from_other_conn() is False
    assert try_lock_from_other_conn() is True
    db_conn.rollback()


def test_schema_mutation_lock_released_on_exception(db_conn: psycopg.Connection) -> None:
    with pytest.raises(RuntimeError, match="boom"), schema_mutation_lock(db_conn):
        raise RuntimeError("boom")
    assert try_lock_from_other_conn() is True
    db_conn.rollback()


def test_apply_pending_migrations_noop_skips_session_lock(
    db_conn: psycopg.Connection,
    tmp_path: Path,
    *,
    machine_identity: ConfiguredMachineIdentity,
) -> None:
    init_repo(tmp_path)
    with (
        psycopg.connect(settings.data_plane.db_url, autocommit=True) as lock_conn,
        schema_mutation_lock(lock_conn),
        psycopg.connect(
            settings.data_plane.db_url,
            autocommit=True,
            options="-c statement_timeout=200",
        ) as conn,
    ):
        assert (
            apply_pending_migrations(
                conn,
                machine_name=machine_identity.name,
                migrations_dir=tmp_path,
                home=resolve_meiva_home(),
            )
            == []
        )


def test_apply_pending_migrations_refuses_non_gateway_before_taking_session_lock(
    db_conn: psycopg.Connection,
    tmp_path: Path,
    *,
    machine_identity: ConfiguredMachineIdentity,
) -> None:
    (tmp_path / f"{SYN}.sql").write_text("-- noop")
    init_repo(tmp_path)
    with psycopg.connect(settings.data_plane.db_url, autocommit=True) as setup_conn:
        setup_conn.execute(
            "INSERT INTO machine_units "
            "(machine_name, home, serve_gateway, serve_agent_runner) "
            "VALUES ('gateway-host', '/Users/meiva/.meiva', true, true) "
            "ON CONFLICT (machine_name, home) DO NOTHING"
        )
    try:
        machine_identity.set(name="runner-a")
        with (
            psycopg.connect(settings.data_plane.db_url, autocommit=True) as lock_conn,
            schema_mutation_lock(lock_conn),
            psycopg.connect(
                settings.data_plane.db_url,
                autocommit=True,
                options="-c statement_timeout=200",
            ) as conn,
            pytest.raises(MigrationAuthorityMismatch),
        ):
            apply_pending_migrations(
                conn,
                machine_name=machine_identity.name,
                migrations_dir=tmp_path,
                home=Path("/home/meiva/.meiva"),
            )
    finally:
        with psycopg.connect(settings.data_plane.db_url, autocommit=True) as cleanup_conn:
            cleanup_conn.execute(
                "DELETE FROM machine_units WHERE machine_name = 'gateway-host' AND home = '/Users/meiva/.meiva'"
            )
