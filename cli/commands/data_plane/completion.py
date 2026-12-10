# meiva:note
# Completing a gateway's data plane after its migrations: the final grants, the write generation,
# the pooler and the consumer checks.
#
# `instance/storage_plan.py:plan_completion` orders the steps; this module is their shell. It reads
# the few facts the plan needs (is this the home's first start, does its authority ledger exist),
# executes each step in order against the home's own Postgres and stops at the first failure.
# `execute_completion` runs any plan or prefix of one, so a test can stop a birth between two steps
# without replacing a function.
#
# meiva:link cli/commands/data_plane/docs/data-plane-pooler-and-stop.md

from __future__ import annotations

import random
import sys
from collections.abc import Generator, Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import assert_never

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import TupleRow

from base import cluster
from base.clock import Timers
from base.cluster import authority
from base.cluster.dataplane import pg_admin, pooler
from base.cluster.derive import runner_db_url_projection
from base.cluster.machine import MachineIdentityReader
from base.cluster.record import ClusterRecord
from base.host.db_authority import delivery as db_delivery_files
from base.host.db_authority import ledger, model
from base.host.db_authority.model import Generation
from base.host.env.dotenv_file import env_file_path, read_env_aliases
from base.host.net.url_secret import url_with_userinfo
from base.host.system.hostport import Host
from base.native_process.child_env import filter_daemon_env
from cli.commands.converge.health_preflight import probe_postgres, probe_redis
from cli.commands.data_plane import cluster_instance as instance
from cli.commands.data_plane import pgbouncer
from cli.commands.data_plane.bringup import db_endpoint, prepare_memory_vectors
from cli.commands.data_plane.config import DataPlaneConfig, data_plane_config_from_boot
from cli.commands.data_plane.instance.storage_plan import (
    ActivateGeneration,
    AdmitGeneration,
    AdoptLogin,
    BirthGeneration,
    CompletionFacts,
    CompletionStep,
    EnsureExtension,
    EnsurePooler,
    InAdminSession,
    MarkProvisioned,
    PrepareVectors,
    ProbeConsumerDatabases,
    ProbeRedis,
    ProveLogins,
    RefuseLegacy,
    ReportAdmitted,
    legacy_home_refusal,
    plan_completion,
)
from cli.commands.data_plane.native import start_bounds
from cli.database import OperatorDatabaseFactory
from cli.database.runtime import CommandRuntime, OsRandom
from cli.start_identity import mark_phase, needs_provision

# meiva:note
# Operator read-only roles the authority invariant admits as grantees (SELECT/USAGE/CONNECT only;
# never group members). Names are data: a home without such a role is unaffected.
READONLY_GRANTEES = ("grafana_ro",)


# meiva:note
# The OS-user administrator on this home's owner-only socket (`peer`), autocommit,
# custody-checked against the home's own postmaster.
@contextmanager
def admin_session(
    rec: ClusterRecord, database: str, *, home: Path
) -> Generator[psycopg.Connection[TupleRow]]:
    url = make_conninfo(pg_admin.pg_admin_url(rec.ports["postgres"], home=home), dbname=database)
    data = instance.pg_data_dir(home)
    with pg_admin.connect(url, expected_data_dir=data, autocommit=True) as conn:
        yield conn


# meiva:note
# Serve exactly `generation` through the owned pooler.
def ensure_pooler(
    config: DataPlaneConfig,
    rec: ClusterRecord,
    database: str,
    home: Path,
    generation: Generation,
    *,
    host: Host,
    machine: MachineIdentityReader,
    macos: bool,
    timers: Timers,
    environ: Mapping[str, str],
    reload_only: bool = False,
) -> None:
    if not config.pgbouncer_enabled:
        return
    spec = pgbouncer.PoolerSpec(
        home=home,
        shape=pgbouncer.PoolerShape(
            pg_port=rec.ports["postgres"],
            listen_port=rec.ports["pgbouncer"],
            db_name=database,
            machine=machine,
            max_client_conn=config.pooler_max_client_conn,
            socket_dir=instance.pg_socket_dir(home),
        ),
        userlist=db_delivery_files.render_userlist(home, generation),
        admin_password=db_delivery_files.read_pooler_admin(home).password,
        binary=pooler.pgbouncer_bin(),
        daemon_env=filter_daemon_env(environ),
        macos=macos,
        bind_wait_s=start_bounds.BIND_WAIT_TIMEOUT_S,
    )
    rc = pgbouncer.ensure_pgbouncer(spec, host=host, timers=timers, reload_only=reload_only)
    if rc:
        raise RuntimeError("pooler did not become ready")


def cmd_converge_pooler(*, command: CommandRuntime) -> int:
    if "gateway" not in command.machine.role():
        print("meiva converge --pooler requires the gateway host.", file=sys.stderr)
        return 1
    home = command.home
    config = data_plane_config_from_boot(command.config)
    if config.is_remote or not config.pgbouncer_enabled:
        print("meiva converge --pooler requires a local, enabled PgBouncer.", file=sys.stderr)
        return 1
    try:
        record = cluster.get_record(home)
        generation = ledger.require_ledger(home).active
        if record is None or generation is None:
            print(
                "meiva converge --pooler requires an initialized local data plane.", file=sys.stderr
            )
            return 1
        ensure_pooler(
            config,
            record,
            cluster.db_identity(config.db_url),
            home,
            generation,
            host=command.host,
            machine=command.machine,
            macos=command.host.platform.system == "darwin",
            timers=command.timers,
            environ=command.config.process_environment(),
            reload_only=True,
        )
    except RuntimeError as error:
        print(f"meiva converge --pooler: {error}", file=sys.stderr)
        return 1
    return 0


# meiva:note
# Both logins of `generation` answer `SELECT 1` through the consumer endpoint (the pooler when
# enabled: SCRAM client auth plus the pass-through hop).
def prove_generation_logins(home: Path, generation: Generation, endpoint: str) -> None:
    secret = ledger.read_secret(home, generation)
    for role in (secret.roles.gateway, secret.roles.runner):
        if error := probe_postgres(url_with_userinfo(endpoint, role.name, role.password)):
            raise RuntimeError(f"write generation {generation.number} login {role.name}: {error}")


# meiva:note
# Point this operator process at the home's active gateway login.
#
# A start that births (or first admits) the generation has no delivery from its own boot, which
# ran before the ledger existed. The login reaches the process through the environment (children
# inherit it) and through the operator's database factory, which every later handle and the
# command's event writer dial through.
def adopt_gateway_login(
    home: Path,
    endpoint: str,
    *,
    environment: MutableMapping[str, str],
    database_factory: OperatorDatabaseFactory,
) -> None:
    grant = db_delivery_files.write_grant(home, "gateway")
    dsn = grant.dsn(endpoint)
    environment["MEIVA_DB_URL"] = dsn
    environment[db_delivery_files.GENERATION_ENV] = str(grant.number)
    database_factory.adopt_login(dsn)


# meiva:note
# Birth: groups, monitor, ledger, generation 0. The database and its schema owner share one
# identifier.
def _birth_generation(
    conn: psycopg.Connection[TupleRow], home: Path, database: str, *, rng: random.Random
) -> Generation:
    owner = database
    groups = model.Groups(gateway=model.GATEWAY_GROUP, runner=model.RUNNER_GROUP)
    authority.ensure_groups(conn, owner=owner, database=database, groups=groups)
    authority.ensure_monitor(conn, database=database)
    ledger.create_ledger(home, owner=owner, groups=groups)
    db_delivery_files.ensure_pooler_admin(
        home, encrypt=partial(authority.scram_verifier, conn), rng=rng
    )
    authority.mint_generation(conn, home, rng=rng)
    generation = ledger.require_ledger(home).generation
    if generation is None:
        raise RuntimeError("birth minted no write generation")
    return generation


# meiva:note
# Ordinary start: re-grant after migrations, converge the monitor, then the invariant holds.
def _admitted_generation(
    conn: psycopg.Connection[TupleRow], home: Path, database: str, *, refresh: bool
) -> Generation:
    current = ledger.load_ledger(home)
    if current is None:
        raise RuntimeError(legacy_home_refusal(home))
    if current.owner != database:
        raise RuntimeError(
            f"the database authority ledger records owner {current.owner!r}, but MEIVA_DB_URL "
            f"names database {database!r}"
        )
    if current.active is None:
        raise RuntimeError(
            "the database authority has no active generation; the interrupted birth must "
            "finish before an ordinary start"
        )
    if refresh:
        authority.ensure_groups(conn, owner=current.owner, database=database, groups=current.groups)
        authority.ensure_monitor(conn, database=database)
    authority.check_invariant(conn, home, database=database, readonly_grantees=READONLY_GRANTEES)
    return current.active


# meiva:note
# The home's own database as a local plane's steps read it: its registry record, the database name
# and the endpoint consumers dial.
#
# A home without a registry record is refused where the first step needs the record, so a legacy
# home still reports its own refusal first.
@dataclass(frozen=True)
class _LocalPlane:
    record: ClusterRecord | None
    database: str
    endpoint: str


# meiva:note
# What one completion carries from step to step: the administrator connection while its session is
# open and the generation the birth or admission settled on. A step returns the stage the next step
# starts from; none of it is changed in place.
@dataclass(frozen=True)
class _Stage:
    conn: psycopg.Connection[TupleRow] | None = None
    generation: Generation | None = None


# meiva:note
# The completion runner and the resources its steps read or update (`environment`,
# `database_factory`). `local` is None on a remote plane, whose steps touch no database of this home.
@dataclass(slots=True)
class _Completion:
    config: DataPlaneConfig
    home: Path
    environment: MutableMapping[str, str]
    database_factory: OperatorDatabaseFactory
    # meiva:note
    # The machine this pass acts on: the pooler launch runs as its child.
    host: Host
    machine: MachineIdentityReader
    macos: bool
    # meiva:note
    # The clock of this completion pass, handed to the steps that wait (the pooler's ready poll
    # and the stop that precedes its restart).
    timers: Timers
    # meiva:note
    # The operating system's generator of the invocation that runs this completion: the birth of a
    # write generation mints its role passwords, the pooler admin password and the generation's API
    # tokens from it. Secret material, so it is the secure generator and not `rng`.
    secure_rng: OsRandom
    local: _LocalPlane | None

    def run(self, steps: tuple[CompletionStep, ...], stage: _Stage) -> _Stage:
        for step in steps:
            stage = self._execute(step, stage)
        return stage

    def _plane(self) -> _LocalPlane:
        if self.local is None:
            raise RuntimeError("a remote-managed plane has no local database to complete")
        return self.local

    def _record(self) -> ClusterRecord:
        record = self._plane().record
        if record is None:
            raise RuntimeError("start lost its port reservation")
        return record

    @staticmethod
    def _admin(stage: _Stage) -> psycopg.Connection[TupleRow]:
        if stage.conn is None:
            raise RuntimeError("the administrator session is not open")
        return stage.conn

    @staticmethod
    def _generation(stage: _Stage) -> Generation:
        if stage.generation is None:
            raise RuntimeError("no write generation has been settled")
        return stage.generation

    def _runner_url(self) -> str:
        env_file = read_env_aliases(env_file_path(self.home))
        return runner_db_url_projection(self.environment, env_file=env_file)

    def _execute(self, step: CompletionStep, stage: _Stage) -> _Stage:
        match step:
            case EnsureExtension() | PrepareVectors() | RefuseLegacy():
                self._prepare(step)
                return stage
            case InAdminSession(steps=inner):
                with admin_session(self._record(), self._plane().database, home=self.home) as conn:
                    settled = self.run(inner, replace(stage, conn=conn))
                return replace(settled, conn=None)
            case (
                BirthGeneration()
                | AdmitGeneration()
                | EnsurePooler()
                | ProveLogins()
                | ActivateGeneration()
            ):
                return self._generation_step(step, stage)
            case AdoptLogin() | ReportAdmitted():
                self._report(step, stage)
                return stage
            case ProbeConsumerDatabases() | ProbeRedis() | MarkProvisioned():
                self._verify(step)
                return stage
            case _:
                assert_never(step)

    def _prepare(self, step: EnsureExtension | PrepareVectors | RefuseLegacy) -> None:
        match step:
            case EnsureExtension():
                cluster.ensure_pgvector_extension(
                    self._plane().database,
                    base_admin_url=pg_admin.pg_admin_url(
                        self._record().ports["postgres"], home=self.home
                    ),
                    expected_data_dir=instance.pg_data_dir(self.home),
                )
            case PrepareVectors():
                prepare_memory_vectors(
                    self.config, home=self.home, database_factory=self.database_factory
                )
            case RefuseLegacy(message=message):
                raise RuntimeError(message)
            case _:
                assert_never(step)

    def _generation_step(
        self,
        step: BirthGeneration | AdmitGeneration | EnsurePooler | ProveLogins | ActivateGeneration,
        stage: _Stage,
    ) -> _Stage:
        home = self.home.resolve()
        database = self._plane().database
        match step:
            case BirthGeneration():
                return replace(
                    stage,
                    generation=_birth_generation(
                        self._admin(stage), home, database, rng=self.secure_rng
                    ),
                )
            case AdmitGeneration(refresh=refresh):
                return replace(
                    stage,
                    generation=_admitted_generation(
                        self._admin(stage), home, database, refresh=refresh
                    ),
                )
            case EnsurePooler():
                ensure_pooler(
                    self.config,
                    self._record(),
                    database,
                    home,
                    self._generation(stage),
                    host=self.host,
                    machine=self.machine,
                    macos=self.macos,
                    timers=self.timers,
                    environ=self.environment,
                )
                return stage
            case ProveLogins():
                prove_generation_logins(home, self._generation(stage), self._plane().endpoint)
                return stage
            case ActivateGeneration():
                if ledger.require_ledger(home).active is None:
                    ledger.activate(home, authority.verify_generation(self._admin(stage), home))
                return stage
            case _:
                assert_never(step)

    def _report(self, step: AdoptLogin | ReportAdmitted, stage: _Stage) -> None:
        match step:
            case AdoptLogin():
                adopt_gateway_login(
                    self.home.resolve(),
                    self._plane().endpoint,
                    environment=self.environment,
                    database_factory=self.database_factory,
                )
            case ReportAdmitted():
                print(f"  ✓ database write generation {self._generation(stage).number} admitted")
            case _:
                assert_never(step)

    def _verify(self, step: ProbeConsumerDatabases | ProbeRedis | MarkProvisioned) -> None:
        match step:
            case ProbeConsumerDatabases():
                for url in (self.config.db_url, self._runner_url()):
                    if error := probe_postgres(url):
                        raise RuntimeError(f"consumer database readiness failed: {error}")
            case ProbeRedis():
                if error := probe_redis(self.config.redis_url):
                    raise RuntimeError(f"consumer Redis readiness failed: {error}")
            case MarkProvisioned():
                mark_phase(self.home, "provisioned")
            case _:
                assert_never(step)


# meiva:note
# Execute `steps` for a gateway's data plane, in order, stopping at the first failure.
#
# `complete_gateway_data_plane` runs the whole plan; a caller that wants to stop a completion at
# a step hands in a prefix of it (`InAdminSession` carries its own steps, so a prefix of the
# session is a session of that prefix). A local plane reads its record, database name and
# consumer endpoint here, before the first step, so a missing `MEIVA_DB_URL` fails the same way
# whatever the steps are.
def execute_completion(
    steps: tuple[CompletionStep, ...],
    config: DataPlaneConfig,
    *,
    home: Path,
    environment: MutableMapping[str, str],
    database_factory: OperatorDatabaseFactory,
    host: Host,
    machine: MachineIdentityReader,
    macos: bool,
    timers: Timers,
    secure_rng: OsRandom,
) -> None:
    local = (
        None
        if config.is_remote
        else _LocalPlane(
            record=cluster.get_record(home),
            database=cluster.db_identity(config.db_url),
            endpoint=db_endpoint(home),
        )
    )
    _Completion(
        config=config,
        home=home,
        environment=environment,
        database_factory=database_factory,
        host=host,
        machine=machine,
        macos=macos,
        timers=timers,
        secure_rng=secure_rng,
        local=local,
    ).run(steps, _Stage())


# meiva:note
# Grant the final schema, establish the write generation, start the pooler, then verify consumer
# credentials, in the order `plan_completion` returns.
#
# Local plane, first start (birth, `needs_provision`): groups -> ledger -> mint generation 0 ->
# pooler serving exactly that pair, proven by a pooled login of each -> activate. Every step is
# idempotent, so an interrupted birth retries to the same generation. Ordinary start: groups
# re-granted after migrations, then the fail-closed catalog invariant; the pooler serves the
# active pair (restarted only when its bytes change). A home without a ledger is a legacy home
# and refuses (`legacy_home_refusal`) — never converted here. `environment` is the launch
# environment a remote plane's runner login is projected from; `macos` words the pooler's install
# hint.
def complete_gateway_data_plane(
    config: DataPlaneConfig,
    *,
    home: Path,
    environment: MutableMapping[str, str],
    refresh_schema: bool = True,
    database_factory: OperatorDatabaseFactory,
    host: Host,
    machine: MachineIdentityReader,
    macos: bool,
    timers: Timers,
    secure_rng: OsRandom,
) -> None:
    local = not config.is_remote
    facts = CompletionFacts(
        home=home,
        remote=config.is_remote,
        refresh_schema=refresh_schema,
        birth=local and needs_provision(home),
        ledger_present=local and ledger.load_ledger(home.resolve()) is not None,
    )
    execute_completion(
        plan_completion(facts),
        config,
        home=home,
        environment=environment,
        database_factory=database_factory,
        host=host,
        machine=machine,
        macos=macos,
        timers=timers,
        secure_rng=secure_rng,
    )
