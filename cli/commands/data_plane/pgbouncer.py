# meiva:note
# Per-cluster PgBouncer transaction pooler: the shell that observes, runs what
# `pooler/convergence.py` plans, and stops it.
#
# The pooled front door consumers dial past about 50 agents (each agent holds 2 Postgres
# connections). PgBouncer is the third per-cluster data-plane process, a peer of this
# cluster's own Postgres and Redis (`cluster_instance.py`), brought up on the cluster's own
# `pgbouncer` port (a registry-record fact; MEIVA_DB_URL carries it) after schema preparation
# and group grants whenever MEIVA_PGBOUNCER_ENABLED (on by default: past about 50 agents
# pooling is the density path). Setting it false is a kill-switch: nothing here runs, converge
# rewrites MEIVA_DB_URL to the direct Postgres port, and every consumer talks to Postgres
# directly through the one URL.
#
# Auth is always authenticated, whatever the cluster secret
# (docs/decisions/2026-09-26-internal-data-plane-always-authenticated.md):
#
# - **client to pgbouncer**: `auth_type = scram-sha-256` against a `userlist.txt` (0600)
#   rendered by `base.host.db_authority.delivery.render_userlist`: exactly the delivered write
#   generation's two logins with their stored SCRAM verifiers, plus the operator admin-console
#   entry `meiva_pooler_admin` (a userlist-only name, never a PostgreSQL role). No plaintext
#   password, no owner entry.
# - **pgbouncer to postgres**: over the owner-only unix socket with SCRAM pass-through. The
#   userlist verifier equals `pg_authid.rolpassword`, so the client's SCRAM keys authenticate
#   the backend hop (`local all all scram-sha-256`); the pooler holds no server credential.
# - **userlist change means restart**: a SIGHUP reload keeps a removed user that already
#   authenticated and still admits its new sessions. A changed userlist needs a fresh pooler.
#
# `pool_mode = transaction`: agent and daemon client pools collapse onto a small set of real
# Postgres backends. Every pooled consumer connects with `prepare_threshold=None` (no
# server-side prepared statements; psycopg3's `0` would mean prepare on the FIRST execution, and
# two fresh connections preparing the same `_pg3_0` name on one backend raise
# DuplicatePreparedStatement), which is what makes transaction pooling safe across the
# different backends a transaction hands out.
#
# POSIX only (macOS brew or Linux apt `pgbouncer`).
# meiva:link cli/commands/data_plane/docs/data-plane-startup/data-plane-startup.md

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, assert_never

import psutil
import psycopg

from base.clock import Deadline, Timers
from base.cluster import ownership, port_preflight
from base.cluster.dataplane import pooler as pooler_files
from base.cluster.machine import MachineIdentityReader
from base.host.boundary.process import stderr_text
from base.host.db_authority.delivery import POOLER_ADMIN
from base.host.private_storage import write_private_bytes
from base.host.proc import process_alive
from base.host.system.hostport import Host
from base.native_process.os_platform import LockTimeoutError, file_lock
from cli.commands.converge.spec import ConvergeCtx
from cli.commands.data_plane._pooler_stop import OwnedPooler
from cli.commands.data_plane.config import DataPlaneConfig, data_plane_config_from_boot
from cli.commands.data_plane.native.start_bounds import (
    require_bind_available,
    wait_for_reachable_bind,
)
from cli.commands.data_plane.pooler.admin import PoolerBusyError, PoolerConsole
from cli.commands.data_plane.pooler.convergence import (
    AnnounceChangedRestart,
    AnnounceDegradedRestart,
    AwaitReachableBind,
    Launch,
    PoolerObservation,
    PoolerStep,
    Reload,
    StopRunning,
    WriteFiles,
    plan_convergence,
)
from cli.commands.data_plane.pooler.identity import anchored_ini, ini_argument
from cli.commands.data_plane.pooler.ini import (
    IDLE_TRANSACTION_TIMEOUT_S,
    TRANSACTION_TIMEOUT_S,
    IniInputs,
    ini_can_reload,
    listen_addresses,
)
from cli.commands.data_plane.pooler.ini import render_ini as render_ini_text
from cli.commands.data_plane.pooler.text import (
    PoolerText,
    install_command,
    not_installed_error,
    not_installed_warning,
    stale_pidfile,
)

# meiva:note
# How long a restart gives the running pooler's safe shutdown, and a stop-only caller's.
RESTART_STOP_WAIT_S = 5.0

# meiva:note
# How long a freshly launched pooler has to answer on its admin console.
READY_WAIT_S = 6.0

# meiva:note
# The pause between two admin-console probes of a pooler that is still starting.
_READY_POLL_S = 0.1

# meiva:note
# The bound on `pgbouncer -d` itself: it daemonizes and returns at once.
_LAUNCH_TIMEOUT_S = 30.0


# meiva:note
# What the rendered ini depends on. `socket_dir` is the directory the running Postgres
# listens on (the one the admin dial uses), never a recomputed canonical one.
@dataclass(frozen=True)
class PoolerShape:
    pg_port: int
    listen_port: int
    db_name: str
    machine: MachineIdentityReader
    max_client_conn: int
    socket_dir: Path
    idle_transaction_timeout_s: int = IDLE_TRANSACTION_TIMEOUT_S
    transaction_timeout_s: int = TRANSACTION_TIMEOUT_S


# meiva:note
# One bring-up of the pooler.
#
# `userlist` is the exact `auth_file` and `admin_password` the admin-console credential it
# carries. `binary` is the resolved pgbouncer path and `daemon_env` the environment the daemon
# is born with (only process mechanics, never configuration or a credential: the boot pass may
# have put the gateway login, the write generation and its API token into the launching process,
# and a daemon would keep them until it restarts). `macos` is the host platform, which words the
# install hint of a pooler that is not installed. The waits are tuning values: how long the
# reachable address may take to appear, the running pooler's safe shutdown, and the new
# pooler's first answer.
@dataclass(frozen=True)
class PoolerSpec:
    shape: PoolerShape
    home: Path
    userlist: bytes = field(repr=False)
    admin_password: str = field(repr=False)
    binary: str
    daemon_env: Mapping[str, str] = field(repr=False)
    macos: bool
    bind_wait_s: float
    stop_wait_s: float = RESTART_STOP_WAIT_S
    ready_wait_s: float = READY_WAIT_S


def userlist_path(home: Path) -> Path:
    return pooler_files.pooler_dir(home) / "userlist.txt"


# meiva:note
# The pgbouncer.ini for this cluster's pooler: the shape's values plus the facts this host
# gives (the declared reachable address adds one bind, the default `localhost` leaves loopback
# alone; the file paths of this home). The statement-ceiling statement is the same constant as
# the client-side SET, imported lazily because this runs in data-plane bring-up, before any
# settings or env load is guaranteed.
def render_ini(shape: PoolerShape, *, home: Path) -> str:
    from base.db import PG_STATEMENT_TIMEOUT_SET_SQL

    return render_ini_text(
        IniInputs(
            db_name=shape.db_name,
            pg_port=shape.pg_port,
            socket_dir=str(shape.socket_dir),
            listen_addrs=tuple(port_preflight.bind_addrs(machine=shape.machine)),
            listen_port=shape.listen_port,
            userlist_path=str(userlist_path(home)),
            logfile=str(pooler_files.logfile_path(home)),
            pidfile=str(pooler_files.pidfile_path(home)),
            max_client_conn=shape.max_client_conn,
            admin_user=POOLER_ADMIN,
            statement_timeout_sql=PG_STATEMENT_TIMEOUT_SET_SQL,
            idle_transaction_timeout_s=shape.idle_transaction_timeout_s,
            transaction_timeout_s=shape.transaction_timeout_s,
        )
    )


def _desired_files(spec: PoolerSpec) -> tuple[tuple[Path, bytes], ...]:
    return (
        (pooler_files.ini_path(spec.home), render_ini(spec.shape, home=spec.home).encode()),
        (userlist_path(spec.home), spec.userlist),
    )


@dataclass(frozen=True)
class _FileChange:
    path: Path
    current: bytes | None = field(repr=False)
    desired: bytes = field(repr=False)

    def can_reload(self) -> bool:
        return (
            self.path.name == "pgbouncer.ini"
            and self.current is not None
            and ini_can_reload(self.current, self.desired)
        )


def _stale_files(spec: PoolerSpec) -> tuple[_FileChange, ...]:
    stale: list[_FileChange] = []
    for path, body in _desired_files(spec):
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        if current != body:
            stale.append(_FileChange(path, current, body))
    return tuple(stale)


# meiva:note
# The resolved path of the ini a pgbouncer process was started with: "" when its command line
# names none (it cannot be this home's, which always starts with `-d <ini>`), None when the
# process cannot be introspected. An unreadable working directory only matters when the
# argument is relative.
def config_of(process: psutil.Process) -> str | None:
    try:
        argument = ini_argument(process.cmdline())
        if argument is None:
            return ""
        cwd = process.cwd() if not argument.startswith("/") else "/"
        return str(Path(anchored_ini(argument, cwd)).resolve())
    except (psutil.AccessDenied, OSError):
        return None


# meiva:note
# Whether `pid` is really THIS home's pooler, and not a stranger that inherited the number.
#
# A stale pidfile can name a recycled process after a crash or explicit force stop. Validate
# its executable and exact configuration path before treating it as a candidate; native custody
# also captures its process birth before any reload or shutdown signal. A process this user
# cannot introspect counts as NOT ours: a pooler that outlives its stop retains custody.
def pid_is_our_pooler(pid: int, *, home: Path) -> bool:
    try:
        process = psutil.Process(pid)
        if process.name() != "pgbouncer":
            return False
        return config_of(process) == str(pooler_files.ini_path(home).resolve())
    except (psutil.Error, OSError):
        return False


# meiva:note
# The pid of a live pgbouncer OWNED BY THIS HOME (from its pidfile), or None.
#
# Stop uses this for stale-pidfile cleanup before capturing native custody. A pidfile that no
# longer names our pooler, because the process is gone or the number was since recycled onto
# someone else, reads as None and is removed, so the next bring-up starts from a clean slate
# instead of re-deciding against the same dead number. A live stranger is reported.
def running_pid(*, home: Path) -> int | None:
    pidfile = pooler_files.pidfile_path(home)
    try:
        pid = int(pidfile.read_text().strip())
    except (FileNotFoundError, ValueError, OSError):
        return None
    if pid_is_our_pooler(pid, home=home):
        return pid
    if process_alive(pid):
        print(stale_pidfile(str(pidfile), pid), file=sys.stderr)
    pidfile.unlink(missing_ok=True)
    return None


def accepting_pooler(listen_port: int, *, home: Path) -> OwnedPooler | None:
    owner = ownership.pooler(pooler_files.ini_path(home), pooler_files.pidfile_path(home))
    if owner is None:
        port_preflight.require_listener(None, listen_port, required=False)
        return None
    custodian = OwnedPooler(owner, listen_port, pooler_files.ini_path(home))
    custodian.require_accepting()
    return custodian


def binary_installed(binary: str) -> bool:
    return Path(binary).exists() or shutil.which(binary) is not None


# meiva:note
# How to install pgbouncer on this platform. The provisioning script is located through the
# process's checkout (`repo_root()`), the one read here that still comes from the process.
def _install_hint(*, macos: bool) -> str:
    from base.paths import repo_root

    return install_command(
        macos=macos, provision_script=str(repo_root() / "scripts/provision/database.sh")
    )


@dataclass(frozen=True)
class _Run:
    spec: PoolerSpec
    text: PoolerText
    custodian: OwnedPooler | None
    changes: tuple[_FileChange, ...]
    previous_ini: bytes | None = field(repr=False)
    # meiva:note
    # The machine this pass acts on: the launch runs as its child, and the ready probes dial it.
    host: Host
    # meiva:note
    # The clock of this convergence pass: its ready wait and the stop that precedes a restart are
    # bounded on it, never on one the pass reads for itself.
    timers: Timers

    def running(self) -> OwnedPooler:
        if self.custodian is None:
            raise RuntimeError("the pooler plan acts on a running pooler that was not observed")
        return self.custodian


def _reload(run: _Run) -> int:
    custodian = run.running()
    custodian.require_accepting()
    console = PoolerConsole(custodian.port, run.spec.admin_password)
    try:
        console.execute("RELOAD", timeout_s=run.spec.ready_wait_s)
    except (psycopg.Error, TimeoutError) as error:
        print(run.text.reload_refused(str(error)), file=sys.stderr)
        return 1
    print(run.text.reloaded())
    return 0


def _stop_for_restart(run: _Run) -> int:
    custodian = run.running()
    spec = run.spec
    deadline = Deadline.after(run.timers, spec.stop_wait_s)
    console = PoolerConsole(custodian.port, spec.admin_password)
    budget = deadline.left()
    if budget is None:
        print(
            run.text.restart_refused("the restart deadline expired before checking the old pool"),
            file=sys.stderr,
        )
        return 1
    try:
        console.pause(deadline=deadline, resume_wait_s=spec.ready_wait_s)
    except (PoolerBusyError, psycopg.Error, TimeoutError) as error:
        reason = str(error) or "the pause did not finish within the restart deadline"
        print(run.text.restart_refused(reason), file=sys.stderr)
        return 1

    stopped = False
    try:
        # PAUSE prevents new backend assignments after the empty-pool check. Give
        # native shutdown its own budget now that transactions cannot hold it open.
        stopped = custodian.stop(deadline=Deadline.after(run.timers, spec.stop_wait_s))
        reason = "the old pooler did not exit within the stop deadline"
    except (TimeoutError, LockTimeoutError) as error:
        reason = str(error)
    finally:
        if not stopped and not custodian.stop_requested() and custodian.identity.live():
            try:
                console.execute("RESUME", timeout_s=spec.ready_wait_s)
            except (TimeoutError, psycopg.Error) as error:
                raise RuntimeError(
                    "could not resume PgBouncer after a refused restart. Check SHOW STATE "
                    "and run RESUME on the PgBouncer admin console if paused"
                ) from error
    if stopped:
        return 0
    if custodian.stop_requested():
        print(run.text.stop_survived(custodian.identity.pid), file=sys.stderr)
    else:
        print(run.text.restart_refused(reason), file=sys.stderr)
    return 1


def _launch(run: _Run, *, port: int, restored_addresses: tuple[str, ...] = ()) -> int:
    spec = run.spec
    text = replace(run.text, listen_port=port)
    ini, pidfile = pooler_files.ini_path(spec.home), pooler_files.pidfile_path(spec.home)
    try:
        result = run.host.run(
            [spec.binary, "-d", str(ini)],
            timeout=_LAUNCH_TIMEOUT_S,
            capture_output=True,
            text=True,
            env=dict(spec.daemon_env),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(text.launch_failed(1, str(error)), file=sys.stderr)
        return 1
    if result.returncode != 0:
        print(text.launch_failed(result.returncode, stderr_text(result)), file=sys.stderr)
        return 1
    # meiva:note
    # `-d` daemonizes and returns at once; wait for the admin console to authenticate. The
    # caller proves each delivered login's pooled backend.
    deadline = Deadline.after(run.timers, spec.ready_wait_s)
    while not pooler_files.admin_reachable(port, spec.admin_password):
        left = deadline.left()
        if left is None:
            print(text.not_ready(), file=sys.stderr)
            return 1
        run.timers.sleep(min(_READY_POLL_S, left))
    if restored_addresses:
        bound = set(restored_addresses) <= port_preflight.listener_addrs(port)
    else:
        bound = pooler_files.pgbouncer_public_listener_reachable(
            port, POOLER_ADMIN, machine=spec.shape.machine
        )
    if not bound:
        # meiva:note
        # A loopback answer alone cannot establish remote readiness. A later
        # convergence pass replaces a degraded pool after the address is available.
        print(text.degraded_after_launch(), file=sys.stderr)
        return 1
    try:
        _ = port_preflight.require_listener(ownership.pooler(ini, pidfile), port)
    except (OSError, RuntimeError) as error:
        print(text.launch_failed(1, str(error)), file=sys.stderr)
        return 1
    print(text.started())
    return 0


def _pooler_absent(run: _Run, ini: Path) -> bool:
    if ownership.pooler(ini, pooler_files.pidfile_path(run.spec.home)) is not None:
        return False
    resolved = str(ini.resolve())
    for process in psutil.process_iter(["name"]):
        if process.info["name"] != "pgbouncer":
            continue
        try:
            if process.uids().real != run.host.uid:
                continue
            if process.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                continue
            if config_of(process) in (None, resolved):
                return False
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            return False
    return True


def _restore_previous_pooler(run: _Run) -> None:
    old, previous = run.custodian, run.previous_ini
    if old is None or previous is None:
        return
    try:
        addresses = _verify_restore_possible(run, old, previous)
        write_private_bytes(old.config, previous)
    except (OSError, RuntimeError, ValueError, psutil.Error) as error:
        print(f"  ✗ PgBouncer recovery refused: {error}", file=sys.stderr)
        return

    print(
        "  · PgBouncer replacement failed. Restoring the previous configuration once.",
        file=sys.stderr,
    )
    if _launch(run, port=old.port, restored_addresses=addresses) == 0:
        print(
            f"  ✓ Previous PgBouncer endpoint on :{old.port} is available. The update failed.",
            file=sys.stderr,
        )
    else:
        print(
            "  ✗ Previous PgBouncer failed to start. Check the pooler log before retrying.",
            file=sys.stderr,
        )


def _verify_restore_possible(run: _Run, old: OwnedPooler, previous: bytes) -> tuple[str, ...]:
    spec = run.spec
    users = userlist_path(spec.home)
    if any(change.path == users for change in run.changes) or users.read_bytes() != spec.userlist:
        raise RuntimeError("userlist changed; an operator must recover the pooler")
    if old.identity.live() or not _pooler_absent(run, old.config):
        raise RuntimeError(
            "the previous or replacement process may still be alive; custody retained"
        )
    for port in {old.port, spec.shape.listen_port}:
        port_preflight.require_listener(None, port, required=False)
    addresses = tuple(
        dict.fromkeys(
            str(addr[0])
            for host in listen_addresses(previous.decode())
            for _, _, _, _, addr in socket.getaddrinfo(
                host,
                old.port,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
                flags=socket.AI_PASSIVE,
            )
        )
    )
    for address in addresses:
        require_bind_available(address, old.port)
    return addresses


def _perform(step: PoolerStep, run: _Run) -> int:
    text = run.text
    match step:
        case WriteFiles():
            for change in run.changes:
                write_private_bytes(change.path, change.desired)
        case Reload():
            return _reload(run)
        case AwaitReachableBind(context):
            if not wait_for_reachable_bind(
                host=text.host, timeout_s=run.spec.bind_wait_s, timers=run.timers
            ):
                print(text.bind_missing(context), file=sys.stderr)
                return 1
        case AnnounceChangedRestart():
            print(text.changed_restart())
        case AnnounceDegradedRestart():
            print(text.degraded_restart(), file=sys.stderr)
        case StopRunning():
            return _stop_for_restart(run)
        case Launch():
            result = _launch(run, port=run.spec.shape.listen_port)
            if result:
                _restore_previous_pooler(run)
            return result
        case _:
            assert_never(step)
    return 0


def ensure_pgbouncer(
    spec: PoolerSpec,
    *,
    host: Host,
    timers: Timers,
    reload_only: bool = False,
) -> int:
    """Converge one owned pool. Explicit live activation permits only RELOAD."""
    if not binary_installed(spec.binary):
        print(not_installed_error(spec.binary, _install_hint(macos=spec.macos)), file=sys.stderr)
        return 1
    directory = pooler_files.pooler_dir(spec.home)
    try:
        with file_lock(directory / "converge.lock", timeout_s=spec.ready_wait_s):
            return _ensure_pgbouncer(spec, host=host, timers=timers, reload_only=reload_only)
    except LockTimeoutError:
        print(
            "PgBouncer convergence is already in progress. Retry after it completes.",
            file=sys.stderr,
        )
        return 1


def _ensure_pgbouncer(spec: PoolerSpec, *, host: Host, timers: Timers, reload_only: bool) -> int:
    shape = spec.shape
    ini = pooler_files.ini_path(spec.home)
    owner = ownership.pooler(ini, pooler_files.pidfile_path(spec.home))
    custodian = OwnedPooler.from_config(owner, ini) if owner is not None else None
    if custodian is not None:
        custodian.require_accepting()
    if custodian is None or custodian.port != shape.listen_port:
        port_preflight.require_listener(None, shape.listen_port, required=False)
    changes = _stale_files(spec)
    public = custodian is not None and pooler_files.pgbouncer_public_listener_reachable(
        custodian.port, POOLER_ADMIN, machine=shape.machine
    )
    observation = PoolerObservation(
        running=custodian is not None,
        restart_required=any(not change.can_reload() for change in changes),
        public_listener=public,
    )
    text = PoolerText(
        host=shape.machine.host(),
        bind_wait_s=spec.bind_wait_s,
        listen_port=shape.listen_port,
        logfile=str(pooler_files.logfile_path(spec.home)),
    )
    if reload_only and (custodian is None or not public or observation.restart_required):
        print(text.reload_requires_restart(), file=sys.stderr)
        return 1
    previous_ini = ini.read_bytes() if custodian is not None else None
    run = _Run(spec, text, custodian, changes, previous_ini, host, timers)
    for step in plan_convergence(observation):
        if failure := _perform(step, run):
            return failure
    return 0


PoolerStop = Literal["not-running", "stopped", "forced"]


# meiva:note
# Stop this home's captured pooler; a previous drain is only waited on.
#
# `force` escalates a pooler whose safe shutdown did not finish within its bound to SIGKILL;
# only a caller that owns an already-quiescent, already-revoked data plane passes it. Returns
# how the stop ended: no pooler of this home was running, the safe shutdown completed, or force
# escalated.
def stop_pgbouncer(*, home: Path, force: bool = False, timers: Timers) -> PoolerStop:
    pid = running_pid(home=home)
    if pid is None:
        return "not-running"
    owner = ownership.pooler(pooler_files.ini_path(home), pooler_files.pidfile_path(home))
    if owner is None:
        return "not-running"
    custodian = OwnedPooler.from_config(owner, pooler_files.ini_path(home))
    deadline = Deadline.after(timers, RESTART_STOP_WAIT_S)
    try:
        if custodian.stop(deadline=deadline):
            return "stopped"
    except (TimeoutError, LockTimeoutError):
        if not force:
            raise
    # meiva:note
    # The safe shutdown's bound is spent, so a forced stop goes straight to its own settle
    # wait; the recorded stop intent is never signalled twice.
    if force and custodian.stop(deadline=deadline, force=True):
        return "forced"
    raise RuntimeError("PgBouncer stop incomplete; custody retained")


# meiva:note
# `current` rewritten onto the toggle-matched port, or None when it needs no change.
#
# Only a URL carrying the OTHER port of this cluster is rewritten; a placeholder, an empty
# value or an operator stand-in naming neither port is left alone.
def _normalized_db_url(
    current: str, *, pg_port: int, pooler_port: int, pooler_enabled: bool
) -> str | None:
    from urllib.parse import urlsplit

    from base.host.env.dotenv_boot import PLACEHOLDER_DB_URL
    from base.host.net.url_secret import url_with_port

    if not current or current == PLACEHOLDER_DB_URL:
        return None
    try:
        port = urlsplit(current).port
    except ValueError:
        return None
    if port is None:
        return None
    want = pooler_port if pooler_enabled else pg_port
    if port != want and port in (pg_port, pooler_port):
        return url_with_port(current, want)
    return None


def ensure_pgbouncer_step(ctx: ConvergeCtx) -> None:
    # meiva:note
    # MEIVA_DB_URL's port follows MEIVA_PGBOUNCER_ENABLED at URL generation, so this step
    # rewrites only a URL carrying this cluster's other port; a stand-in URL naming neither
    # port is left untouched, and a fresh birth already carries the toggle-matched port.
    #
    # A missing pooler binary is reported here and refused by data-plane bring-up; the
    # start-wide host dependency preflight installs it before converge.
    # meiva:link cli/commands/data_plane/docs/data-plane-startup/data-plane-startup.md
    missing = converge_pgbouncer(data_plane_config_from_boot(ctx.read_config()), ctx.meiva_home)
    if missing is not None:
        hint = _install_hint(macos=ctx.host.platform.system == "darwin")
        print(not_installed_warning(missing, hint), file=sys.stderr)


# meiva:note
# The converge step's work for `home` under `config` (see `ensure_pgbouncer_step`): the port
# rewrite, and the pooler binary the step should warn about, or None when there is nothing to
# warn about (no pooler, a remote plane, or the binary is installed).
def converge_pgbouncer(config: DataPlaneConfig, home: Path) -> str | None:
    from dotenv import dotenv_values

    from base.cluster import get_record
    from base.host.env.dotenv_file import upsert_env

    if config.is_remote:
        # meiva:note
        # The pooler is a local-instance component; a remote/SaaS plane's URL is the
        # provider's (its port is not this cluster's), so converge must neither rewrite it nor
        # preflight the local binary.
        return None
    rec = get_record(home)
    if rec is None:
        return None
    env_path = home / ".env"
    current = (dotenv_values(env_path).get("MEIVA_DB_URL") or "").strip()
    normalized = _normalized_db_url(
        current,
        pg_port=rec.ports["postgres"],
        pooler_port=rec.ports["pgbouncer"],
        pooler_enabled=config.pgbouncer_enabled,
    )
    if normalized:
        upsert_env(env_path, {"MEIVA_DB_URL": normalized})
    if not config.pgbouncer_enabled:
        return None
    binary = pooler_files.pgbouncer_bin()
    return None if binary_installed(binary) else binary
