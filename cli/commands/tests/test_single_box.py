"""Single-box birth and ordinary start on the always-authenticated data plane.

Real Postgres 17, PgBouncer and Redis under a temp `$MEIVA_HOME`, driven through
the official start steps (`ensure_gateway_data_plane` -> `prepare_gateway_schema`
-> `cmd_migrations_apply` -> `complete_gateway_data_plane`) with an EMPTY
cluster secret — the single-box default that used to mean "no credentials".

A fresh birth must leave: a NOLOGIN, password-less schema owner; the two
capability groups; write generation 0 active in the private ledger; a pooler
serving exactly that pair with SCRAM (plus the admin console entry); and no
passwordless door for anything but the OS user over the owner-only socket.
"""

from __future__ import annotations

import contextlib
import getpass
import random
import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import TupleRow
from redis.exceptions import RedisError

from base import cluster
from base.clock import SYSTEM_TIMERS
from base.clock.tests.manual_timers import ManualTimers
from base.cluster import authority, ownership
from base.cluster.dataplane import pooler as base_pooler
from base.cluster.dataplane.direct_url import ClusterDirectUrl
from base.cluster.dataplane.pg_tools import pg_tool
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import settings
from base.config.tests.configuration import snapshot_process_config
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import DbConfig
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.db_authority import delivery, ledger, model
from base.host.db_authority.api import API_TOKEN_ENV, ensure_telemetry_token
from base.host.env.registry import process_environment
from base.host.net.url_secret import url_with_userinfo
from base.host.system.tests.fake_commands import real_commands_host
from base.native_process.child_env import daemon_process_env
from base.native_process.os_platform import Platform
from base.paths import meiva_home
from base.paths.tests.homes import point_home
from cli import start_identity
from cli.commands.data_plane import bringup, completion
from cli.commands.data_plane import cluster_instance as ci
from cli.commands.data_plane import pgbouncer as pooler
from cli.commands.data_plane.config import DataPlaneConfig, data_plane_config_from_boot
from cli.commands.data_plane.instance.launch_delivery import LaunchDelivery
from cli.commands.data_plane.instance.storage_plan import (
    BirthGeneration,
    EnsurePooler,
    InAdminSession,
)
from cli.commands.data_plane.native import start_bounds
from cli.commands.data_plane.tests.data_plane_records import data_plane_config as data_plane_config
from cli.commands.data_plane.tests.native_cluster import (
    NATIVE_TEST_SYSTEM,
    cached_pg_template,
    seed_pg_template,
    shutdown_redis,
)
from cli.commands.lifecycle.start.migrations import cmd_migrations_apply
from cli.commands.observability.tests.postgres_receiver import (
    RECEIVER,
    PostgresReceiver,
    dial_as_receiver,
    scrape_like_the_receiver,
)
from cli.commands.tests.test_single_box_static import REPO_ROOT, configure_single_box_home
from cli.database import (
    OperatorDatabaseFactory,
    open_operator_database,
    operator_database_factory,
)
from cli.database.runtime import CommandRuntime
from cli.database.tests.cli_tests import operator_database as operator_database
from cli.database.tests.command_inputs import command_runtime as command_runtime

pytestmark = pytest.mark.skipif(
    not (Path(base_pooler.pgbouncer_bin()).exists() or shutil.which(base_pooler.pgbouncer_bin())),
    reason="pgbouncer not installed (brew/apt)",
)


@dataclass(frozen=True)
class Born:
    home: Path
    record: cluster.ClusterRecord
    values: dict[str, str]
    plane: DataPlaneConfig
    process_env: dict[str, str] = field(default_factory=dict)
    retained_children: list[subprocess.Popen[bytes]] = field(default_factory=list)

    @property
    def pg_port(self) -> int:
        return self.record.ports["postgres"]

    @property
    def pooler_port(self) -> int:
        return self.record.ports["pgbouncer"]

    def endpoint(self) -> str:
        return self.values["MEIVA_DB_URL"]

    def login(self, cls: model.GenerationClass) -> tuple[str, str]:
        secret = ledger.read_secret(self.home, delivery.active_generation(self.home))
        role = secret.roles.of(cls)
        return role.name, role.password

    def dsn(self, cls: model.GenerationClass) -> str:
        name, password = self.login(cls)
        return url_with_userinfo(self.endpoint(), name, password)

    def admin(self) -> psycopg.Connection[TupleRow]:
        return psycopg.connect(
            host=str(ci.pg_socket_dir(self.home)),
            port=self.pg_port,
            dbname="meiva",
            autocommit=True,
        )


def _teardown(born: Born) -> None:
    try:
        pooler.stop_pgbouncer(force=True, home=born.home, timers=SYSTEM_TIMERS)
    finally:
        if (born.home / "pg" / "postmaster.pid").exists():
            cmd = [str(pg_tool("pg_ctl", home=born.home)), "-D", str(born.home / "pg")]
            subprocess.run([*cmd, "-m", "immediate", "stop"], check=False, capture_output=True)
        for child in born.retained_children:
            child.wait(timeout=1)
        if (born.home / "redis" / "redis.conf").exists():
            with contextlib.suppress(RedisError):
                pw = born.values["MEIVA_REDIS_ADMIN_PASSWORD"]
                shutdown_redis(born.record.ports["redis"], pw, save=False)


def _configure(
    home: Path,
    distinct_free_ports: Callable[[int], list[int]],
    unit_plane: DataPlaneConfig,
    *,
    template_seed: Path,
) -> Born:
    c = configure_single_box_home(home, distinct_free_ports, unit_plane)
    seed_pg_template(home, template_seed)
    return Born(c.home, c.record, c.values, c.plane, dict(c.values))


# meiva:note
# The telemetry token a start's converge publishes before its data-plane step: the steps this
# module drives do not include the converge, and `issue-unit` refuses a gateway home without it.
_BORN_TELEMETRY_TOKEN = "born-telemetry-" + "t" * 32


def _prepare_schema(
    born: Born, *, operator_database: OperatorDatabaseFactory, command_runtime: CommandRuntime
) -> None:
    ensure_telemetry_token(born.home, _BORN_TELEMETRY_TOKEN)
    # meiva:note
    # The custody receipt this bring-up writes is validated later against
    # `Platform.current().system` (`base/cluster/postgres.read_receipt`), while
    # `command_runtime.host` is a test double whose default platform is Linux. On macOS the
    # two disagreed: the receipt said `linux` with no native start ticks, and every later read
    # of it raised, so the whole bring-up errored on a tree CI passes (2026-11-08, #6452).
    # The host double is what a step decides with; this value is what the process is observed
    # on, so it comes from the process.
    # host-ok: the custody receipt it writes is read back by base/cluster/postgres.py `read_receipt` against Platform.current().system, so a fixture platform makes it unreadable on macOS (#6452)
    system = Platform.current().system
    rc = bringup.ensure_gateway_data_plane(
        born.plane,
        home=born.home,
        host=real_commands_host(),
        retained_children=born.retained_children,
        database_factory=operator_database,
        machine=command_runtime.machine,
        system=system,
        timers=command_runtime.timers,
        environ=command_runtime.config.process_environment(),
    )
    assert rc == 0
    bringup.prepare_gateway_schema(born.plane, home=born.home)
    cmd_migrations_apply(
        database_factory=operator_database,
        machine=command_runtime.machine,
        config=born.plane,
        home=born.home,
    )


# meiva:note
# Complete a born data plane the way the entry does: the runtime's host facts, its clock, and the
# platform the runtime host reports.
def _complete(
    born: Born, *, operator_database: OperatorDatabaseFactory, command_runtime: CommandRuntime
) -> None:
    completion.complete_gateway_data_plane(
        born.plane,
        home=born.home,
        environment=born.process_env,
        database_factory=operator_database,
        host=real_commands_host(),
        machine=command_runtime.machine,
        macos=command_runtime.host.platform.system == "darwin",
        timers=SYSTEM_TIMERS,
        secure_rng=random.SystemRandom(),
    )


def _birth(
    born: Born, *, operator_database: OperatorDatabaseFactory, command_runtime: CommandRuntime
) -> None:
    _prepare_schema(born, operator_database=operator_database, command_runtime=command_runtime)
    _complete(born, operator_database=operator_database, command_runtime=command_runtime)


@pytest.fixture
def configured(
    pytestconfig: pytest.Config,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    postgres_access: None,
    redis_access: None,
    distinct_free_ports: Callable[[int], list[int]],
    data_plane_config: DataPlaneConfig,
) -> Iterator[Born]:
    # These commands simulate a process entry and deliver its unit environment.
    home = (tmp_path / "home").resolve()
    point_home(monkeypatch, home)
    seed = cached_pg_template(pytestconfig, tmp_path_factory)
    born = _configure(home, distinct_free_ports, data_plane_config, template_seed=seed)
    try:
        yield born
    finally:
        _teardown(born)


@pytest.fixture
def born(
    configured: Born, *, operator_database: OperatorDatabaseFactory, command_runtime: CommandRuntime
) -> Born:
    _birth(configured, operator_database=operator_database, command_runtime=command_runtime)
    return configured


@pytest.fixture(scope="module")
def _born_readonly_cluster(
    pytestconfig: pytest.Config,
    tmp_path_factory: pytest.TempPathFactory,
    distinct_free_ports: Callable[[int], list[int]],
) -> Iterator[Born]:
    home = (tmp_path_factory.mktemp("single-box-readonly") / "home").resolve()
    config = snapshot_process_config()
    seed = cached_pg_template(pytestconfig, tmp_path_factory)
    cb = _configure(
        home, distinct_free_ports, data_plane_config_from_boot(config), template_seed=seed
    )
    machine = ConfiguredMachineIdentity(config)
    system = NATIVE_TEST_SYSTEM
    db = operator_database_factory(
        local_host=machine.host, home=home, open_database=open_operator_database
    )
    try:
        assert (
            bringup.ensure_gateway_data_plane(
                cb.plane,
                home=home,
                host=real_commands_host(),
                retained_children=cb.retained_children,
                database_factory=db,
                machine=machine,
                system=system,
                timers=ManualTimers(),
                environ=config.process_environment(),
            )
            == 0
        )
        bringup.prepare_gateway_schema(cb.plane, home=home)
        cmd_migrations_apply(database_factory=db, machine=machine, config=cb.plane, home=home)
        completion.complete_gateway_data_plane(
            cb.plane,
            home=home,
            environment=cb.process_env,
            database_factory=db,
            host=real_commands_host(),
            machine=machine,
            macos=system == "darwin",
            timers=SYSTEM_TIMERS,
            secure_rng=random.SystemRandom(),
        )
        yield cb
    finally:
        _teardown(cb)


@pytest.fixture
def _born_readonly_home(monkeypatch: pytest.MonkeyPatch, _born_readonly_cluster: Born) -> Born:
    point_home(monkeypatch, _born_readonly_cluster.home)
    return _born_readonly_cluster


@pytest.fixture
def born_readonly(
    _born_readonly_home: Born,
    postgres_access: None,
    redis_access: None,
    operator_database: OperatorDatabaseFactory,
    command_runtime: CommandRuntime,
) -> Born:
    assert command_runtime.home == _born_readonly_home.home
    operator_database.adopt_login(_born_readonly_home.dsn("gateway"))
    return _born_readonly_home


# A login without a stored verifier fails authentication before PostgreSQL
# even reaches its LOGIN check; PgBouncer reports its own SCRAM failure.
_AUTH_REFUSED = (
    "password authentication failed",
    "not permitted to log in",
    "SASL authentication failed",
    "no password supplied",
)


def _refused(connect: Callable[[], object]) -> str:
    with pytest.raises(psycopg.OperationalError) as excinfo:
        connect()
    message = str(excinfo.value)
    assert any(marker in message for marker in _AUTH_REFUSED), message
    return message


def assert_refused(*, host: str, port: int, user: str, password: str, dbname: str) -> str:
    return _refused(
        lambda: psycopg.connect(
            connect_timeout=5, host=host, port=port, user=user, password=password, dbname=dbname
        ).close()
    )


# meiva:note
# A whole DSN — a published endpoint — must be refused for the same reasons: the endpoint a bundle
# advertises carries no login, so dialling it fails authentication before any query.
def assert_conninfo_refused(conninfo: str) -> str:
    return _refused(lambda: psycopg.connect(conninfo, connect_timeout=5).close())


def test_fresh_birth_mints_generation_zero_behind_nologin_owner(
    born_readonly: Born, operator_database: OperatorDatabaseFactory
) -> None:
    born = born_readonly
    current = ledger.require_ledger(born.home)
    assert current.owner == "meiva"
    assert current.active is not None and current.active.number == 0
    assert current.active.origin.kind == "birth"
    with born.admin() as conn:
        owner = conn.execute(
            "SELECT rolcanlogin, rolpassword IS NULL, rolsuper FROM pg_authid WHERE rolname = 'meiva'"
        ).fetchone()
        assert owner == (False, True, False)
        groups = conn.execute(
            "SELECT rolname FROM pg_roles WHERE rolname IN ('meiva_gateway', 'meiva_runner')"
            " AND NOT rolcanlogin ORDER BY 1"
        ).fetchall()
        assert groups == [("meiva_gateway",), ("meiva_runner",)]
        authority.check_invariant(
            conn, born.home, database="meiva", readonly_grantees=completion.READONLY_GRANTEES
        )
    # The start process adopted the delivered gateway login for its own dials.
    assert operator_database.db_url() == born.dsn("gateway")
    assert born.process_env["MEIVA_DB_URL"] == born.dsn("gateway")
    assert born.process_env[delivery.GENERATION_ENV] == "0"
    intent = start_identity.read_intent(born.home)
    assert intent is not None and intent["phase"] == "provisioned"


def test_birth_refuses_unauthenticated_and_owner_logins(born_readonly: Born) -> None:
    born = born_readonly
    socket_dir = str(ci.pg_socket_dir(born.home))
    for host in ("127.0.0.1", socket_dir):
        # The owner exists but can never log in, with or without a password.
        for password in ("", "anything"):
            assert_refused(
                host=host, port=born.pg_port, user="meiva", password=password, dbname="meiva"
            )
    # No password-less door over TCP, even for the OS-user superuser.
    assert_refused(
        host="127.0.0.1", port=born.pg_port, user=getpass.getuser(), password="", dbname="meiva"
    )
    # The pooler admits neither the owner nor a login without its password.
    assert_refused(
        host="127.0.0.1",
        port=born.pooler_port,
        user="meiva",
        password="x",  # noqa: S106 — a wrong credential by design
        dbname="meiva",
    )
    name, _password = born.login("gateway")
    assert_refused(
        host="127.0.0.1",
        port=born.pooler_port,
        user=name,
        password="wrong",  # noqa: S106 — a wrong credential by design
        dbname="meiva",
    )
    # The OS user reaches the administrator only through peer on the owner-only socket.
    with born.admin() as conn:
        assert conn.execute(
            "SELECT rolsuper FROM pg_roles WHERE rolname = session_user"
        ).fetchone() == (True,)


def test_generation_logins_work_with_group_privileges(born_readonly: Born) -> None:
    born = born_readonly
    try:
        with psycopg.connect(born.dsn("gateway"), prepare_threshold=None, autocommit=True) as gw:
            assert gw.execute("SELECT session_user").fetchone() == (born.login("gateway")[0],)
            gw.execute("INSERT INTO agents (id) VALUES (910001)")
            gw.execute("INSERT INTO agents_meta (id, status) VALUES (910001, 'running')")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                gw.execute("CREATE TABLE gateway_must_not_create (id int)")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                gw.execute("SET ROLE meiva")
        with psycopg.connect(born.dsn("runner"), prepare_threshold=None, autocommit=True) as runner:
            assert runner.execute("SELECT count(*) FROM agents WHERE id = 910001").fetchone() == (
                1,
            )
            runner.execute("UPDATE agents_meta SET status = 'idling' WHERE id = 910001")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                runner.execute("INSERT INTO agents (id) VALUES (910002)")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                runner.execute("SET ROLE meiva_gateway")
    finally:
        with born.admin() as conn:
            conn.execute("TRUNCATE agents CASCADE")


def test_pooler_admin_console_is_the_userlist_only_operator_entry(born_readonly: Born) -> None:
    born = born_readonly
    admin = delivery.read_pooler_admin(born.home)
    assert base_pooler.pgbouncer_listener_reachable(born.pooler_port, admin.password)
    assert not base_pooler.pgbouncer_listener_reachable(born.pooler_port, "wrong-password-xxxxx")
    userlist = (born.home / "pgbouncer" / "userlist.txt").read_bytes()
    assert userlist == delivery.render_userlist(born.home, delivery.active_generation(born.home))
    names = [line.split('"')[1] for line in userlist.decode().splitlines()]
    assert names == [*born.login("gateway")[:1], *born.login("runner")[:1], delivery.POOLER_ADMIN]
    assert b"SCRAM-SHA-256$" in userlist
    assert admin.password.encode() not in userlist


def test_pooler_restart_revokes_a_removed_user_a_reload_would_keep(
    born: Born, *, command_runtime: CommandRuntime
) -> None:
    """E11: after a SIGHUP PgBouncer still admits a removed user that had
    authenticated; changed userlist bytes therefore restart the pooler."""
    name, password = born.login("gateway")
    with psycopg.connect(born.dsn("gateway"), prepare_threshold=None) as conn:
        conn.execute("SELECT 1")
    owner_before = ownership.pooler(
        base_pooler.ini_path(meiva_home()), base_pooler.pidfile_path(meiva_home())
    )
    assert owner_before is not None
    admin = delivery.read_pooler_admin(born.home)
    userlist = delivery.render_userlist(born.home, delivery.active_generation(born.home))
    without_gateway = b"".join(
        line
        for line in userlist.splitlines(keepends=True)
        if not line.startswith(f'"{name}"'.encode())
    )
    spec = pooler.PoolerSpec(
        shape=pooler.PoolerShape(
            pg_port=born.pg_port,
            listen_port=born.pooler_port,
            db_name="meiva",
            machine=command_runtime.machine,
            max_client_conn=2000,
            socket_dir=ci.pg_socket_dir(born.home),
        ),
        userlist=without_gateway,
        admin_password=admin.password,
        binary=base_pooler.pgbouncer_bin(),
        daemon_env=daemon_process_env(),
        macos=command_runtime.host.platform.system == "darwin",
        bind_wait_s=start_bounds.BIND_WAIT_TIMEOUT_S,
        home=meiva_home(),
    )
    rc = pooler.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS)
    assert rc == 0
    owner_after = ownership.pooler(
        base_pooler.ini_path(meiva_home()), base_pooler.pidfile_path(meiva_home())
    )
    assert owner_after is not None and owner_after.pid != owner_before.pid
    assert_refused(
        host="127.0.0.1", port=born.pooler_port, user=name, password=password, dbname="meiva"
    )


def test_explicit_pooler_converge_uses_the_active_generation(
    born: Born, *, command_runtime: CommandRuntime
) -> None:
    ini, pidfile = base_pooler.ini_path(born.home), base_pooler.pidfile_path(born.home)
    before = ownership.pooler(ini, pidfile)
    command_runtime.machine.set(role=("gateway",))
    plane = command_runtime.config.view.data_plane
    plane.db_url, plane.redis_url = born.plane.db_url, born.plane.redis_url
    plane.pgbouncer_enabled = True
    plane.pooler_max_client_conn = born.plane.pooler_max_client_conn
    original = ini.read_text()
    ini.write_text(
        original.replace("idle_transaction_timeout = 300", "idle_transaction_timeout = 0")
    )
    assert completion.cmd_converge_pooler(command=command_runtime) == 0
    assert "idle_transaction_timeout = 300" in ini.read_text()
    assert before is not None and ownership.pooler(ini, pidfile) == before


def test_ordinary_start_refuses_a_stray_group_member_and_leaves_it_untouched(
    born: Born,
    operator_database: OperatorDatabaseFactory,
    *,
    command_runtime: CommandRuntime,
) -> None:
    with born.admin() as conn:
        conn.execute(
            "CREATE ROLE meiva_g7_runner LOGIN PASSWORD 'stale-password-xyz' IN ROLE meiva_runner"
        )
    with pytest.raises(model.CatalogRefusedError, match="meiva_g7_runner"):
        _complete(born, operator_database=operator_database, command_runtime=command_runtime)
    with born.admin() as conn:
        assert conn.execute(
            "SELECT rolcanlogin FROM pg_roles WHERE rolname = 'meiva_g7_runner'"
        ).fetchone() == (True,)
    assert delivery.active_generation(born.home).number == 0


def test_ordinary_start_holds_on_an_invariant_violation(
    born: Born,
    operator_database: OperatorDatabaseFactory,
    *,
    command_runtime: CommandRuntime,
) -> None:
    with born.admin() as conn:
        conn.execute("CREATE ROLE foreign_writer LOGIN PASSWORD 'foreign-password'")
        conn.execute("GRANT INSERT ON agents TO foreign_writer")
    with pytest.raises(model.CatalogRefusedError, match="foreign_writer"):
        _complete(born, operator_database=operator_database, command_runtime=command_runtime)


def test_ordinary_start_refuses_a_home_without_a_ledger_before_any_effect(
    configured: Born,
    capsys: pytest.CaptureFixture[str],
    operator_database: OperatorDatabaseFactory,
    *,
    command_runtime: CommandRuntime,
) -> None:
    start_identity.mark_phase(configured.home, "provisioned")
    assert (
        bringup.ensure_gateway_data_plane(
            configured.plane,
            home=configured.home,
            host=real_commands_host(),
            retained_children=configured.retained_children,
            database_factory=operator_database,
            machine=command_runtime.machine,
            system=NATIVE_TEST_SYSTEM,
            timers=command_runtime.timers,
            environ=command_runtime.config.process_environment(),
        )
        == 1
    )
    assert "no conversion exists" in capsys.readouterr().err
    assert not (configured.home / "pg").exists()
    with pytest.raises(RuntimeError, match="no database authority ledger"):
        _complete(configured, operator_database=operator_database, command_runtime=command_runtime)


# meiva:note
# A birth that stops after the pooler is up and before its logins are proven leaves generation 0
# pending, and the next start settles on that same generation. The first start is the completion
# plan cut before `ProveLogins`, run as it is by `execute_completion`.
def test_interrupted_birth_retries_to_the_same_generation(
    configured: Born,
    operator_database: OperatorDatabaseFactory,
    *,
    command_runtime: CommandRuntime,
) -> None:
    macos = command_runtime.host.platform.system == "darwin"
    _prepare_schema(
        configured, operator_database=operator_database, command_runtime=command_runtime
    )

    completion.execute_completion(
        (InAdminSession((BirthGeneration(), EnsurePooler())),),
        configured.plane,
        home=configured.home,
        environment=configured.process_env,
        database_factory=operator_database,
        host=real_commands_host(),
        machine=command_runtime.machine,
        macos=macos,
        timers=SYSTEM_TIMERS,
        secure_rng=random.SystemRandom(),
    )

    interrupted = ledger.require_ledger(configured.home)
    assert interrupted.active is None
    assert interrupted.pending is not None and interrupted.pending.number == 0
    _complete(configured, operator_database=operator_database, command_runtime=command_runtime)
    settled = ledger.require_ledger(configured.home)
    assert settled.active is not None and settled.active.number == 0


def test_launched_services_receive_their_class_login_only(born_readonly: Born) -> None:
    from base.sessions.env_forwarding import managed_service_env
    from cli.commands.lifecycle.root_driver import service_extra_env
    from services.supervision.roster.service_spec import BOTH, ServiceSpec

    born = born_readonly
    # The launcher's settings-free serve-gateway read (a born single box).
    launch = LaunchDelivery(
        home=born.home,
        remote_data_plane=False,
        environment={"MEIVA_MACHINE_SERVE_GATEWAY": "true"},
        env_file={},
    )

    gateway = ServiceSpec(
        session="gateway", cmd="x", capabilities=frozenset({"gateway"}), requires_db=True
    )
    runner = ServiceSpec(
        session="ops", cmd="x", capabilities=frozenset({"agent-runner"}), requires_db=True
    )
    frontend = ServiceSpec(
        session="frontend", cmd="x", capabilities=frozenset({"gateway"}), requires_db=False
    )
    assert service_extra_env(gateway, delivery=launch, roles=_ROLES)["MEIVA_DB_URL"] == born.dsn(
        "gateway"
    )
    assert service_extra_env(runner, delivery=launch, roles=_ROLES)["MEIVA_DB_URL"] == born.dsn(
        "runner"
    )
    assert service_extra_env(runner, delivery=launch, roles=_ROLES)[delivery.GENERATION_ENV] == "0"
    assert "MEIVA_DB_URL" not in service_extra_env(frontend, delivery=launch, roles=_ROLES)
    # The born single box authenticates its API: each service is delivered its class
    # token, the database-free frontend included, and never the root itself.
    tokens = ledger.read_secret(born.home, delivery.active_generation(born.home)).api
    assert (
        service_extra_env(gateway, delivery=launch, roles=_ROLES)[API_TOKEN_ENV] == tokens.gateway
    )
    assert service_extra_env(runner, delivery=launch, roles=_ROLES)[API_TOKEN_ENV] == tokens.runner
    assert (
        service_extra_env(frontend, delivery=launch, roles=_ROLES)[API_TOKEN_ENV] == tokens.gateway
    )
    # meiva:note
    # A service that runs on every host kind takes the host's own class (task #5979): runner
    # here, because a single box runs agent shells, and gateway on a gateway-only host.
    anywhere = ServiceSpec("pty-sessions", "x", BOTH, False, api_access_from_host=True)
    assert (
        service_extra_env(anywhere, delivery=launch, roles=_ROLES)[API_TOKEN_ENV] == tokens.runner
    )
    gateway_only = service_extra_env(anywhere, delivery=launch, roles=frozenset({"gateway"}))
    assert gateway_only[API_TOKEN_ENV] == tokens.gateway and "MEIVA_DB_URL" not in gateway_only
    root = managed_service_env(settings.general.service_path, environ=process_environment())
    assert "MEIVA_DB_URL" not in root and delivery.GENERATION_ENV not in root
    assert API_TOKEN_ENV not in root


_ROLES = frozenset({"gateway", "agent-runner"})


def _collector_postgres_receiver(
    born: Born, *, operator_database: OperatorDatabaseFactory, command_runtime: CommandRuntime
) -> PostgresReceiver:
    """The rendered collector config's PostgreSQL receiver; the whole rendered
    text carries no credential of the data plane."""
    import yaml

    from cli.commands.observability import otel_collector as oc
    from cli.commands.observability.inputs import collector_settings_from_boot

    plane = born.plane
    config = command_runtime.config
    config.set_field("telemetry_otlp_enabled", True)
    config.set_field("db_url", plane.db_url)
    config.set_field("redis_url", plane.redis_url)
    config.set_field("redis_admin_password", plane.redis_admin_password)
    config.set_field("cluster_secret", plane.cluster_secret)
    command_runtime.machine.set(name="test-machine")
    rendered = oc.generate_config(
        REPO_ROOT,
        born.home,
        _ROLES,
        settings=collector_settings_from_boot(config),
        database_factory=operator_database,
        machine=command_runtime.machine,
    )
    secret = ledger.read_secret(born.home, delivery.active_generation(born.home))
    credentials = {
        "gateway generation": secret.roles.gateway.password,
        "runner generation": secret.roles.runner.password,
        "pooler admin": delivery.read_pooler_admin(born.home).password,
    }
    leaked = [name for name, value in credentials.items() if value in rendered]
    assert leaked == [], f"collector config carries credentials: {leaked}"
    parsed = object_of(yaml.safe_load, rendered)
    assert is_object_dict(parsed), "the collector template renders a YAML mapping"
    receivers = parsed["receivers"]
    assert is_object_dict(receivers), "the rendered config carries a receivers mapping"
    return RECEIVER.validate_python(receivers["postgresql"])


def test_collector_postgres_receiver_keeps_no_credential(
    born_readonly: Born,
    operator_database: OperatorDatabaseFactory,
    *,
    command_runtime: CommandRuntime,
) -> None:
    """The collector's PostgreSQL receiver logs in as the stable monitoring
    role by `peer` over the owner-only socket: no password at rest in its
    config and no application data."""
    born = born_readonly
    receiver = _collector_postgres_receiver(
        born, operator_database=operator_database, command_runtime=command_runtime
    )
    assert receiver["username"] == authority.MONITOR_ROLE
    assert receiver["transport"] == "unix"
    assert receiver["databases"] == ["meiva"]
    scrape_like_the_receiver(receiver)
    with dial_as_receiver(receiver, "meiva") as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT id FROM agents LIMIT 1")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO agents (id) VALUES (920001)")
    # No password exists for the role: TCP (SCRAM) never admits it.
    assert_refused(
        host="127.0.0.1",
        port=born.pg_port,
        user=authority.MONITOR_ROLE,
        password=receiver["password"],
        dbname="meiva",
    )

    with born.admin() as conn:
        authority.check_invariant(
            conn, born.home, database="meiva", readonly_grantees=completion.READONLY_GRANTEES
        )
    # The unchanged config keeps scraping.
    assert (
        _collector_postgres_receiver(
            born, operator_database=operator_database, command_runtime=command_runtime
        )
        == receiver
    )
    scrape_like_the_receiver(receiver)


def test_direct_exemption_dials_postgres_as_the_delivered_login(
    born_readonly: Born, command_runtime: CommandRuntime
) -> None:
    """With pooling on, the admin-plane `direct=True` dial swaps only the port to
    the real Postgres (this home's own record) and keeps the delivered login."""
    born = born_readonly

    # meiva:note
    # The factory builds each handle's dial slice from the live process settings, which the suite
    # runs with pooling off; the handle opener is where the factory takes its slice from outside.
    def open_pooled(
        config: DbConfig, gate: ProcessDbGate, direct_url: ClusterDirectUrl
    ) -> Database:
        return open_operator_database(replace(config, pgbouncer_enabled=True), gate, direct_url)

    pooled = operator_database_factory(
        local_host=command_runtime.machine.host,
        home=command_runtime.home,
        open_database=open_pooled,
    )
    pooled.adopt_login(born.dsn("gateway"))
    handle = pooled()
    assert handle.direct_url() == url_with_userinfo(
        born.endpoint().replace(str(born.pooler_port), str(born.pg_port)), *born.login("gateway")
    )
    with handle.connect(direct=True) as conn:
        assert conn.execute("SELECT inet_server_port(), session_user").fetchone() == (
            born.pg_port,
            born.login("gateway")[0],
        )
    with handle.connect() as conn:  # pooled: the one access URL
        assert conn.execute("SELECT session_user").fetchone() == (born.login("gateway")[0],)
