# meiva:note
# Bringing a real pgbouncer up, reloading it and restarting it, against the real process.
#
# The decisions (reload, restart, wait, announce) are asserted as plans in
# `pooler/test_pooler_convergence.py`; here the shell executes them on a real pooler under a
# private home: its files are written 0600, it answers on its admin console, an unchanged one
# keeps its process, a changed userlist or a lost reachable listener gets a new one, and a
# listener or pidfile the home's custody cannot account for refuses before anything is written.
#
# pgbouncer treats a failed bind on one `listen_addr` entry as a warning and keeps running on the
# rest. That is what degraded a boot-time pooler to loopback-only for two days (an earlier task,
# 2026-08-16), and here a pooler started without the reachable address is the degraded one.

from __future__ import annotations

import os
import signal
import socket
import stat
import subprocess
import time
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import psutil
import psycopg
import pytest

from base.clock import SYSTEM_TIMERS
from base.cluster import port_preflight
from base.cluster.dataplane import pooler as pooler_files
from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig
from base.cluster.dataplane.pg_tools import throwaway_postgres
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.deploy.tests.containers import free_port
from base.host.db_authority.delivery import POOLER_ADMIN
from base.host.private_storage import write_private_bytes
from base.host.system.tests.fake_commands import fake_host, real_commands_host
from base.paths import meiva_home
from cli.commands.data_plane import pgbouncer
from cli.commands.data_plane.tests.native_processes import (
    ADMIN_PASSWORD,
    kill_pooler,
    owned_pooler,
    pooler_spec,
)
from cli.database.tests.command_inputs import command_machine as command_machine
from cli.database.tests.command_inputs import command_runtime as command_runtime


@pytest.fixture(autouse=True)
def reaped_pooler(unit_home: Path, postgres_access: None) -> Iterator[None]:
    """The pooler's admin console speaks the Postgres protocol, so every test here is admitted
    to it; whatever pooler a test left under its home is killed with the test."""
    del postgres_access
    yield
    kill_pooler(unit_home / "pgbouncer")


# meiva:note
# The address a packet to the outside would leave from, or None without a route. A UDP connect()
# picks the route without sending anything (TEST-NET destination).
def _route_address() -> str | None:
    try:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as probe:
            probe.connect(("192.0.2.1", 9))
            return str(probe.getsockname()[0])
    except OSError:
        return None


def _bindable(address: str) -> bool:
    try:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
            probe.bind((address, 0))
    except OSError:
        return False
    return True


# meiva:note
# An address of this host that is not a loopback alias and that a pooler can bind: another
# loopback address where the whole 127/8 is local, the default-route address elsewhere.
def _assigned_reachable_address() -> str:
    for candidate in ("127.0.0.2", _route_address()):
        if candidate is not None and _bindable(candidate):
            return candidate
    raise AssertionError("this host has no address besides loopback the pooler can bind")


def test_a_fresh_start_writes_private_files_and_brings_up_a_pooler_that_answers(
    unit_home: Path, command_machine: MachineIdentityReader, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = pooler_spec(command_machine, listen_port=free_port(), socket_dir=unit_home)

    assert pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 0

    assert "✓ pgbouncer started" in capsys.readouterr().out
    owner = owned_pooler(unit_home)
    assert owner is not None and owner.live()
    assert pooler_files.admin_reachable(spec.shape.listen_port, ADMIN_PASSWORD)
    assert not pooler_files.admin_reachable(spec.shape.listen_port, "not-the-admin-password")
    for name in ("pgbouncer.ini", "userlist.txt"):
        mode = stat.S_IMODE((unit_home / "pgbouncer" / name).stat().st_mode)
        assert mode & 0o077 == 0, f"{name} is readable by others"
    assert POOLER_ADMIN in (unit_home / "pgbouncer" / "userlist.txt").read_text()


# meiva:note
# The reachable address is not up within the bound: a fresh start must NOT birth a pooler that
# would silently degrade to loopback-only. TEST-NET-1 is never assigned to an interface.
def test_a_reachable_address_that_never_appears_launches_nothing(
    unit_home: Path, command_machine: ConfiguredMachineIdentity, capsys: pytest.CaptureFixture[str]
) -> None:
    command_machine.set(host="192.0.2.1")
    spec = pooler_spec(command_machine, listen_port=free_port(), socket_dir=unit_home)

    assert pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 1

    err = capsys.readouterr().err
    assert "'192.0.2.1' is not assigned to any local interface" in err
    assert "silently degrade" in err and "private network" in err
    assert owned_pooler(unit_home) is None
    assert not (unit_home / "pgbouncer" / "pgbouncer.pid").exists()


def test_an_unchanged_running_pooler_is_reloaded_and_keeps_its_process(
    unit_home: Path, command_machine: MachineIdentityReader, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = pooler_spec(command_machine, listen_port=free_port(), socket_dir=unit_home)
    assert pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 0
    first = owned_pooler(unit_home)
    capsys.readouterr()

    assert pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 0

    assert "already running" in capsys.readouterr().out
    assert owned_pooler(unit_home) == first
    log = (unit_home / "pgbouncer" / "pgbouncer.log").read_text()
    assert "RELOAD command issued" in log, "the pooler was told to re-read its configuration"


def _start_pooler_before_idle_tuning(
    unit_home: Path, command_machine: MachineIdentityReader, direct: str
) -> pgbouncer.PoolerSpec:
    pg_port = urlsplit(direct).port
    assert pg_port is not None
    with psycopg.connect(direct, autocommit=True) as pg:
        pg.execute("CREATE TABLE reload_receipt (id int)")
        socket_row = pg.execute("SHOW unix_socket_directories").fetchone()
        assert socket_row is not None
    port = free_port()
    users = f'"{POOLER_ADMIN}" "{ADMIN_PASSWORD}"\n"meiva" "fixture-only"\n'.encode()
    spec = pooler_spec(
        command_machine, listen_port=port, socket_dir=Path(str(socket_row[0])), userlist=users
    )
    spec = replace(
        spec,
        shape=replace(
            spec.shape, pg_port=pg_port, db_name="meiva_citest", idle_transaction_timeout_s=2
        ),
    )
    ini = pooler_files.ini_path(unit_home)
    desired = pgbouncer.render_ini(spec.shape, home=unit_home)
    previous = (
        "\n".join(
            line
            for line in desired.splitlines()
            if not line.startswith(("idle_transaction_timeout", "transaction_timeout", "tcp_keep"))
        )
        + "\n"
    )
    write_private_bytes(pgbouncer.userlist_path(unit_home), users)
    write_private_bytes(ini, previous.encode())
    subprocess.run([spec.binary, "-d", str(ini)], check=True, capture_output=True, timeout=5)
    deadline = time.monotonic() + 5
    while not pooler_files.admin_reachable(port, ADMIN_PASSWORD):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return spec


def test_reload_applies_idle_limit_to_an_existing_orphaned_transaction(
    unit_home: Path,
    command_machine: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    with throwaway_postgres(config=throwaway_config) as direct:
        spec = _start_pooler_before_idle_tuning(unit_home, command_machine, direct)
        port = spec.shape.listen_port
        ini = pooler_files.ini_path(unit_home)
        first = owned_pooler(unit_home)
        assert first is not None
        pooled = f"postgresql://meiva:fixture-only@127.0.0.1:{port}/meiva_citest"
        admin_dsn = f"postgresql://{POOLER_ADMIN}:{ADMIN_PASSWORD}@127.0.0.1:{port}/pgbouncer"
        with closing(psycopg.connect(pooled)) as orphan:
            orphan.execute("INSERT INTO reload_receipt VALUES (1)")
            assert (
                pgbouncer.ensure_pgbouncer(
                    spec,
                    host=real_commands_host(),
                    timers=SYSTEM_TIMERS,
                    reload_only=True,
                )
                == 0
            )
            assert owned_pooler(unit_home) == first
            assert not (ini.parent / "stop-intent.json").exists()
            with psycopg.connect(admin_dsn, autocommit=True) as admin:
                values = {row[0]: row[1] for row in admin.execute("SHOW CONFIG")}
                assert values["idle_transaction_timeout"] == "2"
                assert values["transaction_timeout"] == "600"
                assert [
                    values[key]
                    for key in ("tcp_keepalive", "tcp_keepidle", "tcp_keepintvl", "tcp_keepcnt")
                ] == ["1", "60", "10", "6"]
            with psycopg.connect(pooled, autocommit=True, connect_timeout=2) as fresh:
                assert fresh.execute("SELECT 1").fetchone() == (1,)
                fresh.execute("BEGIN")
                fresh.execute("SELECT pg_sleep(3)")
                fresh.execute("COMMIT")
                assert fresh.execute("SELECT count(*) FROM reload_receipt").fetchone() == (0,)
            with pytest.raises(psycopg.Error, match="idle transaction timeout"):
                orphan.execute("COMMIT")


# meiva:note
# A SIGHUP reload keeps a removed user that already authenticated and still admits its new
# sessions, so changed userlist bytes restart a healthy pooler; only a fresh process revokes.
def test_a_changed_userlist_restarts_the_pooler_instead_of_reloading_it(
    unit_home: Path, command_machine: MachineIdentityReader, capsys: pytest.CaptureFixture[str]
) -> None:
    port = free_port()
    assert (
        pgbouncer.ensure_pgbouncer(
            pooler_spec(command_machine, listen_port=port, socket_dir=unit_home),
            host=real_commands_host(),
            timers=SYSTEM_TIMERS,
        )
        == 0
    )
    first = owned_pooler(unit_home)
    assert first is not None
    capsys.readouterr()
    extra = f'"{POOLER_ADMIN}" "{ADMIN_PASSWORD}"\n"meiva_g1_runner" "other"\n'.encode()

    changed = pooler_spec(command_machine, listen_port=port, socket_dir=unit_home, userlist=extra)
    path = pgbouncer.userlist_path(unit_home)
    original = path.read_bytes()
    assert (
        pgbouncer.ensure_pgbouncer(
            changed,
            host=real_commands_host(),
            timers=SYSTEM_TIMERS,
            reload_only=True,
        )
        == 1
    )
    assert path.read_bytes() == original
    assert owned_pooler(unit_home) == first

    assert pgbouncer.ensure_pgbouncer(changed, host=real_commands_host(), timers=SYSTEM_TIMERS) == 0

    assert "a reload never revokes" in capsys.readouterr().out
    second = owned_pooler(unit_home)
    assert second is not None and second.live() and second != first
    assert not first.live(), "the old process was ended, not reloaded"
    assert b"meiva_g1_runner" in (unit_home / "pgbouncer" / "userlist.txt").read_bytes()


def test_a_listen_port_change_restarts_the_owned_pool_on_the_new_port(
    unit_home: Path, command_machine: MachineIdentityReader
) -> None:
    old = pooler_spec(command_machine, listen_port=free_port(), socket_dir=unit_home)
    host = real_commands_host()
    assert pgbouncer.ensure_pgbouncer(old, host=host, timers=SYSTEM_TIMERS) == 0
    first = owned_pooler(unit_home)
    assert first is not None
    port = free_port()
    desired = replace(old, shape=replace(old.shape, listen_port=port))
    assert pgbouncer.ensure_pgbouncer(desired, host=host, timers=SYSTEM_TIMERS) == 0
    assert not first.live()
    assert pooler_files.admin_reachable(port, ADMIN_PASSWORD)


@pytest.mark.parametrize(
    "failure", ["exit", "changed_credentials", "live_replacement", "old_port_taken"]
)
def test_failed_replacement_restores_only_an_available_previous_endpoint(
    unit_home: Path,
    command_machine: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    with (
        throwaway_postgres(config=throwaway_config) as direct,
        closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as occupied,
    ):
        old = _start_pooler_before_idle_tuning(unit_home, command_machine, direct)
        _assert_replacement_failure(old, occupied, failure, capsys)


def _assert_replacement_failure(
    old: pgbouncer.PoolerSpec,
    occupied: socket.socket,
    failure: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = owned_pooler(old.home)
    assert before is not None
    ini = pooler_files.ini_path(old.home)
    previous = ini.read_bytes()
    port = free_port()
    desired = replace(old, shape=replace(old.shape, listen_port=port))
    if failure == "changed_credentials":
        desired = replace(desired, userlist=old.userlist + b'"new_user" "fixture-only"\n')
    calls: list[bytes] = []
    real = real_commands_host()

    def launch(argv: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(ini.read_bytes())
        if len(calls) > 1 or failure == "live_replacement":
            actual = real.run(
                argv, capture_output=True, text=True, timeout=5, env=dict(old.daemon_env)
            )
            assert actual.returncode == 0, actual.stderr
            if len(calls) > 1:
                return actual
        if failure == "old_port_taken":
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            occupied.bind(("127.0.0.1", old.shape.listen_port))
            occupied.listen()
        return subprocess.CompletedProcess(argv, 1, "", "injected replacement launch failure")

    assert (
        pgbouncer.ensure_pgbouncer(
            desired,
            host=fake_host(commands=launch),
            timers=SYSTEM_TIMERS,
        )
        == 1
    )
    assert not before.live()
    err = capsys.readouterr().err
    assert "injected replacement launch failure" in err
    if failure == "exit":
        assert len(calls) == 2 and calls[-1] == previous == ini.read_bytes()
        assert "Previous PgBouncer endpoint" in err
        dsn = f"postgresql://meiva:fixture-only@127.0.0.1:{old.shape.listen_port}/meiva_citest"
        with psycopg.connect(dsn, connect_timeout=2) as client:
            assert client.execute("SELECT 1").fetchone() == (1,)
    else:
        assert len(calls) == 1 and calls[0] == ini.read_bytes()
        assert "PgBouncer recovery refused" in err


# meiva:note
# A pooler born without the reachable address answers on loopback, so a loopback probe reads it
# healthy. Bring-up finds its public listener missing, ends it and starts one that binds both.
def test_a_pooler_without_its_reachable_listener_is_restarted_into_a_double_bind(
    unit_home: Path, command_machine: ConfiguredMachineIdentity, capsys: pytest.CaptureFixture[str]
) -> None:
    port = free_port()
    assert (
        pgbouncer.ensure_pgbouncer(
            pooler_spec(command_machine, listen_port=port, socket_dir=unit_home),
            host=real_commands_host(),
            timers=SYSTEM_TIMERS,
        )
        == 0
    )
    degraded = owned_pooler(unit_home)
    assert degraded is not None
    capsys.readouterr()
    address = _assigned_reachable_address()
    command_machine.set(host=address)

    assert (
        pgbouncer.ensure_pgbouncer(
            pooler_spec(command_machine, listen_port=port, socket_dir=unit_home),
            host=real_commands_host(),
            timers=SYSTEM_TIMERS,
        )
        == 0
    )

    out = capsys.readouterr()
    assert f"NOT listening on the reachable address '{address}'" in out.err
    assert "✓ pgbouncer started" in out.out
    healthy = owned_pooler(unit_home)
    assert healthy is not None and healthy.live() and healthy != degraded
    assert not degraded.live()
    assert address in port_preflight.listener_addrs(port)


def test_a_missing_binary_fails_before_anything_is_written(
    unit_home: Path, command_machine: MachineIdentityReader, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = pooler_spec(
        command_machine,
        listen_port=free_port(),
        socket_dir=unit_home,
        binary=str(unit_home / "no-such" / "pgbouncer"),
    )

    assert pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 1

    err = capsys.readouterr().err
    assert "MEIVA_PGBOUNCER_ENABLED is set but pgbouncer is not installed" in err
    assert not (unit_home / "pgbouncer" / "pgbouncer.ini").exists()
    assert owned_pooler(unit_home) is None


@pytest.mark.parametrize(
    ("macos", "install", "other"),
    [(True, "brew install pgbouncer", "database.sh"), (False, "database.sh", "brew install")],
)
def test_the_install_hint_of_a_missing_binary_is_the_platforms_the_spec_names(
    unit_home: Path,
    command_machine: MachineIdentityReader,
    capsys: pytest.CaptureFixture[str],
    macos: bool,
    install: str,
    other: str,
) -> None:
    spec = pooler_spec(
        command_machine,
        listen_port=free_port(),
        socket_dir=unit_home,
        binary=str(unit_home / "no-such" / "pgbouncer"),
        macos=macos,
    )

    assert pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 1

    err = capsys.readouterr().err
    assert install in err and other not in err


# meiva:note
# A listener on the pooler's port that the home's custody cannot account for is a refusal
# before any file is written or signal sent: native readiness never authorizes changes to a
# foreign listener.
def test_a_foreign_listener_on_the_pooler_port_refuses_before_any_file_is_written(
    unit_home: Path, command_machine: MachineIdentityReader
) -> None:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as foreign:
        foreign.bind(("127.0.0.1", 0))
        foreign.listen()
        spec = pooler_spec(
            command_machine, listen_port=foreign.getsockname()[1], socket_dir=unit_home
        )

        with pytest.raises(RuntimeError, match="no owned data-plane process"):
            pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS)

    assert not (unit_home / "pgbouncer" / "pgbouncer.ini").exists()
    assert owned_pooler(unit_home) is None


# meiva:note
# The pidfile holds a bare pid, and a stale one eventually names a recycled process. Untreated
# that wedges the cluster: bring-up would read the live number as "already running", SIGHUP a
# stranger, start nothing and never rewrite the pidfile. This process is the stranger: a real
# live pid that is definitely not a pgbouncer.
def test_a_recycled_pid_in_the_pidfile_is_refused_before_any_file_is_written(
    unit_home: Path, command_machine: MachineIdentityReader
) -> None:
    pidfile = unit_home / "pgbouncer" / "pgbouncer.pid"
    pidfile.parent.mkdir()
    pidfile.write_text(str(os.getpid()))
    spec = pooler_spec(command_machine, listen_port=free_port(), socket_dir=unit_home)

    with pytest.raises(RuntimeError, match="cannot verify this home's PgBouncer"):
        pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS)

    assert not (unit_home / "pgbouncer" / "pgbouncer.ini").exists()


# meiva:note
# Only process mechanics cross into the daemon, never configuration or a credential: the boot
# pass may have put the gateway login, the write generation and its API token into the launching
# process, and a daemon would keep them until it restarts. The environment of the running
# daemon is read back from the process table.
def test_the_pooler_daemon_is_born_with_exactly_the_environment_it_is_given(
    unit_home: Path, command_machine: MachineIdentityReader
) -> None:
    assert "MEIVA_HOME" in os.environ, "the test process carries a MEIVA_ variable to withhold"
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    spec = pooler_spec(
        command_machine, listen_port=free_port(), socket_dir=unit_home, daemon_env=env
    )

    assert pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 0

    owner = owned_pooler(unit_home)
    assert owner is not None
    seen = psutil.Process(owner.pid).environ()
    assert seen["PATH"] == "/usr/bin:/bin" and seen["LANG"] == "C.UTF-8"
    assert not [name for name in seen if name.startswith("MEIVA_")]


# meiva:note
# A normal start cannot force a pooler past its held drain. PgBouncer 1.23 and later runs
# SIGTERM as a shutdown that waits for every client to disconnect: it closes its listeners and
# stays alive for as long as a client is connected (here, an idle admin console). Bring-up must
# neither restart it nor write over it nor start a second one on its port; it refuses with
# custody retained, and the pooler goes on draining.
def test_a_pooler_draining_a_held_client_keeps_custody_and_is_not_replaced(
    unit_home: Path, command_machine: MachineIdentityReader
) -> None:
    port = free_port()
    spec = pooler_spec(command_machine, listen_port=port, socket_dir=unit_home)
    assert pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 0
    old = owned_pooler(unit_home)
    assert old is not None
    files = (
        (unit_home / "pgbouncer" / "pgbouncer.ini").read_bytes(),
        pgbouncer.userlist_path(meiva_home()).read_bytes(),
    )
    console = f"postgresql://{POOLER_ADMIN}:{ADMIN_PASSWORD}@127.0.0.1:{port}/pgbouncer"

    with psycopg.connect(console, autocommit=True) as held:
        assert held.execute("SHOW VERSION").fetchone() is not None
        assert old.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 5
        while port_preflight.strict_listeners_on(port):
            assert time.monotonic() < deadline, "the pooler never closed its listeners"
            time.sleep(0.05)

        with pytest.raises(RuntimeError, match="custody retained"):
            pgbouncer.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS)

        assert old.live(), "a normal start must retain a pooler still draining its client"
        assert pgbouncer.running_pid(home=meiva_home()) == old.pid, "no replacement may be launched"
        assert (
            (unit_home / "pgbouncer" / "pgbouncer.ini").read_bytes(),
            pgbouncer.userlist_path(meiva_home()).read_bytes(),
        ) == files
