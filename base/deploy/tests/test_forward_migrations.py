import subprocess
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import psycopg
import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import ConnectionPool, PoolTimeout

from base.cluster import postgres
from base.cluster.authority import ensure_groups
from base.cluster.dataplane import pooler
from base.cluster.dataplane.pg_admin import OwnerAuthority, pg_socket_dir
from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig
from base.cluster.dataplane.pg_tools import pg_start_env, pg_tool
from base.cluster.provision import provision_database
from base.db.code_version_gate import ProcessDbGate, read_minimum_code_version
from base.db.pooled_session import restore_pooled_session
from base.deploy.schema.forward_markers import (
    RUNTIME_PUBLICATION_FEED_INDEX,
    RUNTIME_PUBLICATION_REFERENCE,
    RUNTIME_RECORD_USAGE_PENDING,
    RUNTIME_TIMELINE_INDEX,
    RUNTIME_USAGE_RECEIPTS,
    ConcurrentIndex,
    ForwardMigration,
)
from base.deploy.schema.migration_history import PRE_RESET_SET, RESET_ANCHOR
from base.deploy.schema.migrations import (
    BASELINE_NAME,
    MIGRATION_LOCK_KEY,
    MIGRATIONS_DIR,
    RECORD_COORDINATES,
    RUNTIME_EFFECTS_GATEWAY_READ,
    CodeBehindSchema,
    MigrationAuthorityMismatch,
    MigrationError,
    MigrationFailed,
    MigrationHistoryGap,
    applied_migration_names,
    apply_forward_migration,
    apply_pending_migrations,
    check_schema_version,
    schema_mutation_lock,
)
from base.deploy.schema.tests.migration_support import init_repo, set_table_to
from base.deploy.schema.tests.migration_support import (
    reset_schema_migrations_state as reset_schema_migrations_state,
)
from base.deploy.tests.containers import free_port, native_test_system
from base.deploy.tests.pgbouncer import SECRET, pgbouncer_in_front
from base.host.db_authority.model import GATEWAY_GROUP, RUNNER_GROUP, Groups
from base.host.exit_codes import CODE_BEHIND_MINIMUM_EXIT_CODE
from base.host.net.resilience import retry_sleep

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


@pytest.fixture
def authority(throwaway_config: ThrowawayConfig, tmp_path: Path) -> Iterator[OwnerAuthority]:
    home = tmp_path / "native"
    home.mkdir()
    data = home / "pg"
    socket = pg_socket_dir(home=home)
    port = free_port()
    children: list[subprocess.Popen[bytes]] = []
    env = pg_start_env(throwaway_config.environ)
    subprocess.run(  # noqa: S603 — native test binary and a private data directory
        [str(pg_tool("initdb", home=home)), "-D", str(data), "-U", "meiva", "--auth=trust"],
        check=True,
        cwd=home,
        env=env,
        capture_output=True,
    )
    admin_url = make_conninfo("", user="meiva", dbname="postgres", host=str(socket), port=port)
    try:
        postgres.start(
            data,
            port,
            [
                str(pg_tool("postgres", home=home)),
                "-D",
                str(data),
                "-p",
                str(port),
                "-h",
                "127.0.0.1",
                "-k",
                str(socket),
                "-c",
                "max_prepared_transactions=10",
            ],
            env,
            ready=lambda: _postgres_ready(admin_url),
            retained_children=children,
            timers=throwaway_config.timers,
            system=native_test_system(),
        )
        with psycopg.connect(admin_url, autocommit=True) as admin:
            _ = admin.execute("CREATE ROLE forward_owner NOLOGIN")
            _ = admin.execute("CREATE ROLE meiva_citest LOGIN")
            _ = admin.execute("CREATE DATABASE forward_db OWNER forward_owner")
        authority = OwnerAuthority(admin_url, "forward_db", "forward_owner", data)
        with authority.session(autocommit=True) as conn:
            _ = conn.execute("CREATE TABLE schema_migrations (name text PRIMARY KEY)")
            _ = conn.execute("INSERT INTO schema_migrations VALUES (%s)", (BASELINE_NAME,))
            _ = conn.execute(
                "CREATE TABLE deployment_state (id integer PRIMARY KEY, min_code_version bigint)"
            )
            _ = conn.execute("INSERT INTO deployment_state VALUES (1, 0)")
            _ = conn.execute(
                "CREATE TABLE machine_units (machine_name text, home text, serve_gateway boolean)"
            )
        yield authority
    finally:
        _ = postgres.stop(data, retained_children=children, timers=throwaway_config.timers)
        socket.rmdir()


@pytest.fixture(params=(False, True), ids=("no-gateway-group", "gateway-group-present"))
def runtime_timeline_owner(
    authority: OwnerAuthority, request: pytest.FixtureRequest
) -> OwnerAuthority:
    identity = "meiva_test_effects_legacy"
    if request.param:
        with psycopg.connect(authority.admin_url, autocommit=True) as admin:
            _ = admin.execute("CREATE ROLE meiva_gateway NOLOGIN")
    assert provision_database(identity, base_admin_url=authority.admin_url)
    owner = replace(authority, database=identity, owner=identity)
    with PostgresSaver.from_conn_string(owner.conninfo) as saver:
        saver.setup()
    return owner


def _assert_timeline_expansion_pending(conn: psycopg.Connection, *, grant_recorded: bool) -> None:
    assert conn.execute("SELECT to_regclass('agent_runtime_streams')").fetchone() == (None,)
    assert conn.execute("SELECT to_regclass('agent_runtime_usage_receipts')").fetchone() == (None,)
    applied = applied_migration_names(conn)
    assert (RUNTIME_EFFECTS_GATEWAY_READ in applied) is grant_recorded
    assert RECORD_COORDINATES not in applied


@pytest.mark.parametrize("grant_recorded", (False, True), ids=("pending-grant", "historical-stamp"))
@pytest.mark.parametrize("retry_timeline", (False, True), ids=("next-step", "retry"))
def test_timeline_forward_can_retry_and_continue_without_ordinary_start(
    runtime_timeline_owner: OwnerAuthority, grant_recorded: bool, retry_timeline: bool
) -> None:
    root = MIGRATIONS_DIR
    authority = runtime_timeline_owner
    names = (
        RUNTIME_TIMELINE_INDEX,
        RUNTIME_PUBLICATION_REFERENCE,
        RUNTIME_PUBLICATION_FEED_INDEX,
        RUNTIME_USAGE_RECEIPTS,
        RUNTIME_RECORD_USAGE_PENDING,
    )
    gateway_can_read = (
        "SELECT has_table_privilege('meiva_gateway', 'public.agent_runtime_effects', 'SELECT')"
    )
    with authority.session(autocommit=True) as conn:
        _ = conn.execute("DROP TABLE IF EXISTS runtime_record_usage_pending")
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
            (
                [
                    *names,
                    RUNTIME_EFFECTS_GATEWAY_READ,
                    RECORD_COORDINATES,
                ],
            ),
        )
        if grant_recorded:
            _ = conn.execute(
                "INSERT INTO schema_migrations (name) VALUES (%s)", (RUNTIME_EFFECTS_GATEWAY_READ,)
            )
        apply_pending_migrations(
            conn, machine_name=lambda: "test-runner", migrations_dir=root, home=root.parent
        )
        _assert_timeline_expansion_pending(conn, grant_recorded=grant_recorded)
        check_schema_version(conn, migrations_dir=root)
        old_floor = read_minimum_code_version(conn)
        fleet_checks: list[str] = []

        def require_fleet(marker: ForwardMigration) -> tuple[int, int]:
            fleet_checks.append(marker.name)
            return read_minimum_code_version(conn), old_floor + 1

        timeline, *later_expansions = names
        steps = (timeline, *names) if retry_timeline else names
        for name in steps:
            apply_forward_migration(
                conn,
                name=name,
                machine_name=lambda: "test-runner",
                migrations_dir=root,
                home=root.parent,
                authority=authority,
                require_fleet=require_fleet,
                pooler_clients=list,
            )
        assert fleet_checks == [timeline, *later_expansions]
        ended: list[int] = []
        gate = ProcessDbGate(version=lambda: old_floor, process="test", end_process=ended.append)
        with pytest.raises(RuntimeError, match="Incompatible"):
            gate.observe_minimum(read_minimum_code_version(conn))
        assert len(ended) == 1
        assert RUNTIME_EFFECTS_GATEWAY_READ in applied_migration_names(conn)
        assert RECORD_COORDINATES in applied_migration_names(conn)
        if not grant_recorded and conn.execute(
            "SELECT to_regrole('meiva_gateway') IS NOT NULL"
        ).fetchone() == (True,):
            assert conn.execute(gateway_can_read).fetchone() == (True,)
    with psycopg.connect(
        make_conninfo(authority.admin_url, dbname=authority.database), autocommit=True
    ) as conn:
        ensure_groups(
            conn,
            owner=authority.owner,
            database=authority.database,
            groups=Groups(gateway=GATEWAY_GROUP, runner=RUNNER_GROUP),
        )
        assert conn.execute(gateway_can_read).fetchone() == (True,)
        check_schema_version(conn, migrations_dir=root)


def _postgres_ready(url: str) -> bool:
    with suppress(psycopg.OperationalError), psycopg.connect(url, connect_timeout=1):
        return True
    return False


def _apply(
    conn: psycopg.Connection,
    path: Path,
    marker: ForwardMigration,
    checked: list[ForwardMigration],
    authority: OwnerAuthority,
    *,
    pooler_clients: Callable[[], Iterable[tuple[str, str]]] = list,
    max_unnamed_attempts: int = 5,
    unnamed_retry_delay_s: float = 0.2,
    sleep: Callable[[float], None] = retry_sleep,
) -> None:
    def prove_fleet(entry: ForwardMigration) -> tuple[int, int]:
        checked.append(entry)
        return read_minimum_code_version(conn), 11

    apply_forward_migration(
        conn,
        name=marker.name,
        machine_name=lambda: "gateway",
        migrations_dir=path,
        home=path,
        manifest=(marker,),
        authority=authority,
        require_fleet=prove_fleet,
        pooler_clients=pooler_clients,
        max_unnamed_attempts=max_unnamed_attempts,
        unnamed_retry_delay_s=unnamed_retry_delay_s,
        sleep=sleep,
    )


def test_forward_apply_is_explicit_and_old_compatible_checkout_keeps_marker(
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    path = migrations / f"{_NAME}.sql"
    path.write_text(_BODY)
    init_repo(tmp_path)
    checked: list[ForwardMigration] = []
    with authority.session(autocommit=True) as conn:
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
            _apply(conn, migrations, _MARKER, checked, authority)
            _apply(conn, migrations, _MARKER, checked, authority)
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
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    (tmp_path / f"{_NAME}.sql").write_text(_BODY)
    init_repo(tmp_path)
    with authority.session(autocommit=True) as conn:
        with pytest.raises(MigrationFailed, match="Schema contract failed"):
            _apply(conn, tmp_path, replace(_MARKER, verify="SELECT false"), [], authority)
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


def test_unauthorized_forward_apply_never_probes_or_writes(
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    (tmp_path / f"{_NAME}.sql").write_text(_BODY)
    init_repo(tmp_path)
    checked: list[ForwardMigration] = []
    with authority.session(autocommit=True) as conn:
        _ = conn.execute(
            "INSERT INTO machine_units (machine_name, home, serve_gateway) "
            "VALUES ('owner', '/different-home', true)"
        )
        try:
            with pytest.raises(MigrationAuthorityMismatch):
                _apply(conn, tmp_path, _MARKER, checked, authority)
            assert checked == []
            assert applied_migration_names(conn) == {BASELINE_NAME}
        finally:
            _ = conn.execute("DELETE FROM machine_units WHERE machine_name = 'owner'")


def test_concurrent_index_retries_invalid_definition_match_and_refuses_conflicts(
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    statement = (
        "CREATE UNIQUE INDEX CONCURRENTLY forward_idx ON public.forward_fixture USING btree (id)"
    )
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
    with authority.session(autocommit=True) as conn:
        _ = conn.execute(_BODY)
        try:
            _ = conn.execute("CREATE INDEX forward_idx ON public.forward_fixture (id)")
            with pytest.raises(MigrationFailed, match="Conflicting definition"):
                _apply(conn, tmp_path, marker, [], authority)
            assert applied_migration_names(conn) == {BASELINE_NAME}
            _ = conn.execute("DROP INDEX public.forward_idx")
            _ = conn.execute("INSERT INTO public.forward_fixture VALUES (1), (1)")
            with pytest.raises(MigrationFailed, match="duplicate"):
                _apply(conn, tmp_path, marker, [], authority)
            assert conn.execute(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = 'public.forward_idx'::regclass"
            ).fetchone() == (False,)
            assert applied_migration_names(conn) == {BASELINE_NAME}
            _ = conn.execute("DELETE FROM public.forward_fixture")
            _apply(conn, tmp_path, marker, [], authority)
            check_schema_version(conn, migrations_dir=tmp_path, manifest=(marker,))
            assert applied_migration_names(conn) == {BASELINE_NAME, _NAME}
        finally:
            _ = conn.execute("DROP TABLE public.forward_fixture")


def test_direct_owner_lock_is_exclusive_and_pooler_clients_are_refused(
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    with authority.session(autocommit=True) as first, authority.session(autocommit=True) as second:
        with schema_mutation_lock(first):
            assert second.execute(
                "SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_KEY,)
            ).fetchone() == (False,)
        with schema_mutation_lock(second):
            assert first.execute(
                "SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_KEY,)
            ).fetchone() == (False,)

    native = conninfo_to_dict(authority.admin_url)
    url = make_conninfo(
        "", user="meiva", host="127.0.0.1", dbname=authority.database, port=native["port"]
    )
    with (
        pgbouncer_in_front(url, pool_size=1) as pooled,
        psycopg.connect(pooled, autocommit=True, application_name="meiva:writer:v10") as first,
        psycopg.connect(pooled, autocommit=True, application_name="meiva:writer:v11") as second,
    ):
        for client in (first, second):
            with pytest.raises(RuntimeError, match="native PostgreSQL owner socket"):
                _apply(client, tmp_path, _MARKER, [], authority)

        (tmp_path / f"{_NAME}.sql").write_text(_BODY)
        init_repo(tmp_path)
        port = first.info.port

        def clients() -> list[tuple[str, str]]:
            return [
                (client.application, client.describe()) for client in pooler.clients(port, SECRET)
            ]

        with (
            authority.session(autocommit=True) as conn,
            pytest.raises(MigrationError, match=r"user=meiva_citest.*meiva:writer:v10"),
        ):
            _apply(conn, tmp_path, _MARKER, [], authority, pooler_clients=clients)


def test_old_owner_login_refuses_forward_apply(authority: OwnerAuthority, tmp_path: Path) -> None:
    with psycopg.connect(authority.admin_url, autocommit=True) as admin:
        _ = admin.execute("ALTER ROLE forward_owner LOGIN")
    with (
        authority.session(autocommit=True) as conn,
        pytest.raises(RuntimeError, match="NOLOGIN schema owner"),
    ):
        _apply(conn, tmp_path, _MARKER, [], authority)


def test_forward_apply_requires_old_pool_transactions_to_drain(
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    (tmp_path / f"{_NAME}.sql").write_text(_BODY)
    init_repo(tmp_path)
    with authority.session(autocommit=True) as conn:
        _ = conn.execute("CREATE TABLE public.writer_data (id integer)")
        _ = conn.execute("UPDATE deployment_state SET min_code_version = 10")
        exits: list[int] = []

        def pool(version: int) -> ConnectionPool:
            gate = ProcessDbGate(
                version=lambda: version, process="writer", end_process=exits.append
            )

            def restore(client: psycopg.Connection) -> None:
                restore_pooled_session(client, gate=gate)

            return ConnectionPool(
                authority.conninfo,
                open=True,
                min_size=1,
                max_size=1,
                kwargs={"application_name": gate.application_name(), "autocommit": True},
                configure=restore,
                check=restore,
                timeout=0.5,
            )

        with pool(11) as compatible, pool(12) as newer:
            with pool(10) as stale:
                with stale.connection() as old, old.transaction():
                    _ = old.execute("INSERT INTO public.writer_data VALUES (10)")
                    with pytest.raises(
                        MigrationError, match=r"idle in transaction.*meiva:writer:v10"
                    ):
                        _apply(conn, tmp_path, _MARKER, [], authority)
                    assert read_minimum_code_version(conn) == 11
                    assert applied_migration_names(conn) == {BASELINE_NAME}
                    assert conn.execute(
                        "SELECT to_regclass('public.forward_fixture')"
                    ).fetchone() == (None,)
                    with compatible.connection() as current:
                        _ = current.execute("INSERT INTO public.writer_data VALUES (11)")
                with pytest.raises(PoolTimeout), stale.connection():
                    pytest.fail("The next old checkout must not pass the raised floor")
                assert exits and set(exits) == {CODE_BEHIND_MINIMUM_EXIT_CODE}

            with compatible.connection() as first, newer.connection() as current:
                _apply(conn, tmp_path, _MARKER, [], authority)
                _ = first.execute("INSERT INTO public.writer_data VALUES (11)")
                _ = current.execute("INSERT INTO public.writer_data VALUES (12)")
                assert applied_migration_names(conn) == {BASELINE_NAME, _NAME}


def test_forward_apply_refuses_unresolved_prepared_transactions(
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    (tmp_path / f"{_NAME}.sql").write_text(_BODY)
    init_repo(tmp_path)
    with authority.session(autocommit=True) as conn:
        _ = conn.execute("CREATE TABLE writer_data (id integer)")
        _ = conn.execute("BEGIN")
        _ = conn.execute("INSERT INTO writer_data VALUES (10)")
        _ = conn.execute("PREPARE TRANSACTION 'forward_fixture_prepared'")
        try:
            with pytest.raises(
                MigrationError, match="prepared transaction 'forward_fixture_prepared'"
            ):
                _apply(conn, tmp_path, _MARKER, [], authority)
            assert applied_migration_names(conn) == {BASELINE_NAME}
        finally:
            _ = conn.execute("ROLLBACK PREPARED 'forward_fixture_prepared'")
        _apply(conn, tmp_path, _MARKER, [], authority)
        _ = conn.execute("DROP TABLE IF EXISTS public.forward_fixture")


def test_forward_apply_retries_transient_unnamed_writer_and_succeeds(
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    (tmp_path / f"{_NAME}.sql").write_text(_BODY)
    init_repo(tmp_path)
    samples = iter(
        [
            [("", "127.0.0.1:41001 db=forward_db user=meiva state=active")],
            [("", "127.0.0.1:41001 db=forward_db user=meiva state=active")],
            [("meiva:writer:v11", "127.0.0.1:41001 db=forward_db user=meiva state=active")],
        ]
    )
    sleeps: list[float] = []
    with authority.session(autocommit=True) as conn:
        try:
            _apply(
                conn,
                tmp_path,
                _MARKER,
                [],
                authority,
                pooler_clients=lambda: next(samples),
                max_unnamed_attempts=4,
                unnamed_retry_delay_s=0.2,
                sleep=sleeps.append,
            )
            assert applied_migration_names(conn) == {BASELINE_NAME, _NAME}
            assert sleeps == [0.2, 0.2]
        finally:
            _ = conn.execute("DROP TABLE IF EXISTS public.forward_fixture")


def test_forward_apply_refuses_persistent_unnamed_writer_after_max_attempts(
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    (tmp_path / f"{_NAME}.sql").write_text(_BODY)
    init_repo(tmp_path)
    sleeps: list[float] = []
    with authority.session(autocommit=True) as conn:
        with pytest.raises(MigrationError, match=r"app=''"):
            _apply(
                conn,
                tmp_path,
                _MARKER,
                [],
                authority,
                pooler_clients=lambda: [
                    ("", "127.0.0.1:41002 db=forward_db user=meiva state=active")
                ],
                max_unnamed_attempts=3,
                unnamed_retry_delay_s=0.2,
                sleep=sleeps.append,
            )
        assert sleeps == [0.2, 0.2]
        assert applied_migration_names(conn) == {BASELINE_NAME}
        assert conn.execute("SELECT to_regclass('public.forward_fixture')").fetchone() == (None,)


def test_forward_apply_fails_immediately_on_non_empty_stale_app(
    authority: OwnerAuthority, tmp_path: Path
) -> None:
    (tmp_path / f"{_NAME}.sql").write_text(_BODY)
    init_repo(tmp_path)
    sleeps: list[float] = []
    with authority.session(autocommit=True) as conn:
        with pytest.raises(MigrationError, match=r"meiva:writer:v10"):
            _apply(
                conn,
                tmp_path,
                _MARKER,
                [],
                authority,
                pooler_clients=lambda: [
                    ("", "127.0.0.1:41003 db=forward_db user=meiva state=active"),
                    ("meiva:writer:v10", "127.0.0.1:41004 db=forward_db user=meiva state=active"),
                ],
                max_unnamed_attempts=5,
                unnamed_retry_delay_s=0.2,
                sleep=sleeps.append,
            )
        assert sleeps == []
        assert applied_migration_names(conn) == {BASELINE_NAME}
        assert conn.execute("SELECT to_regclass('public.forward_fixture')").fetchone() == (None,)
