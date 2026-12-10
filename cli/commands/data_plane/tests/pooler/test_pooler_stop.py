# meiva:note
# The native PgBouncer stop owner against real poolers.
#
# A pooler with a transaction in flight keeps a safe shutdown waiting, which is the situation a
# stop has to be correct in: it records the exact native birth before the first signal, signals
# once, and never aborts the waiting transaction on a retry. The first group runs against a
# pooler in front of a real throwaway Postgres; the second against a bare pooler, where the
# files and processes around the signal are what is asserted.

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import signal
import socket
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from pathlib import Path
from threading import Thread

import psutil
import psycopg
import pytest

from base.clock import SYSTEM_TIMERS, Deadline
from base.clock.tests.manual_timers import ManualTimers
from base.cluster import port_preflight
from base.cluster.machine import MachineIdentityReader
from base.host.system.tests.fake_commands import real_commands_host
from base.native_process.ownership import OwnedProcess
from base.paths import meiva_home
from base.telemetry import EventPipeline
from cli.commands.data_plane import maintenance_stop
from cli.commands.data_plane import pgbouncer as pooler
from cli.commands.data_plane._pooler_stop import OwnedPooler
from cli.commands.data_plane.config import DataPlaneConfig
from cli.commands.data_plane.pooler.stop_intent import NativeBirth, native_birth, render_intent
from cli.commands.data_plane.tests.native_processes import (
    ADMIN_PASSWORD,
    pooler_spec,
    running_pooler,
    sleeping_child,
)
from cli.commands.data_plane.tests.native_processes import native_pooler as native_pooler
from cli.database.tests.cli_tests import operator_database as operator_database
from cli.database.tests.cli_tests import operator_pipeline as operator_pipeline
from cli.database.tests.command_inputs import command_machine as command_machine
from cli.database.tests.command_inputs import command_runtime as command_runtime

_ABSENT_REDIS = "redis://127.0.0.1:1"


def pooler_plane(config: DataPlaneConfig) -> DataPlaneConfig:
    return dataclasses.replace(
        config,
        db_url="postgresql://meiva@127.0.0.1:12345/test",
        redis_url=_ABSENT_REDIS,
        redis_admin_password="",
    )


# meiva:note
# The stop's budget starts before its process scans, so it must outlast them on a busy host or
# the stop expires before it reaches the pooler ("maintenance kept its hold") and never waits on
# the transaction this test holds open. The wait on the pooler then ends the budget, which is the
# failure `custody retained` names.
_STOP_BUDGET_S = 2.0


@pytest.mark.parametrize(
    ("preexisting_drain", "compensation_retry"), [(False, False), (False, True), (True, False)]
)
def test_repeated_normal_stop_preserves_waiting_transaction(
    native_pooler: tuple[OwnedPooler, str, str],
    preexisting_drain: bool,
    compensation_retry: bool,
    operator_pipeline: Callable[[], EventPipeline],
    data_plane_config: DataPlaneConfig,
    unit_home: Path,
) -> None:
    custodian, pooled, direct = native_pooler
    with psycopg.connect(pooled) as client:
        client.execute("INSERT INTO pooler_stop_receipt VALUES (42)")
        if preexisting_drain:
            custodian.identity.send_signal(signal.SIGINT)
            deadline = time.monotonic() + 5
            while port_preflight.require_listener(
                custodian.identity, custodian.port, required=False
            ):
                assert time.monotonic() < deadline, "private pooler did not begin draining"
                time.sleep(0.01)
        for _attempt in range(2):
            failure: RuntimeError | TimeoutError | None = None
            try:
                if _attempt and compensation_retry:
                    pooler.stop_pgbouncer(home=meiva_home(), timers=SYSTEM_TIMERS)
                else:
                    maintenance_stop.stop(
                        pooler_plane(data_plane_config),
                        _STOP_BUDGET_S,
                        home=unit_home,
                        uid=os.getuid(),
                        producer=operator_pipeline,
                        timers=SYSTEM_TIMERS,
                    )
            except (RuntimeError, TimeoutError) as exc:
                failure = exc
            assert custodian.identity.live(), "retry must not immediately abort the waiting pooler"
            assert client.execute("SELECT value FROM pooler_stop_receipt").fetchone() == (42,)
            assert failure is not None and "custody retained" in str(failure)
        client.commit()
    assert custodian.stop(deadline=Deadline(at=time.monotonic() + 5, timers=SYSTEM_TIMERS))
    with psycopg.connect(direct) as conn:
        assert conn.execute("SELECT value FROM pooler_stop_receipt").fetchone() == (42,)
    assert not custodian.identity.live()


# meiva:note
# A busy host's socket scan is slow enough for a retained drain to finish while its listeners
# are scanned: once the client commits and the birth exits, `_listeners()` sees a gone birth and
# returns `None`, and `stop` converges as stopped.
@pytest.mark.parametrize(("force", "budget"), [(False, 5.0), (True, -1.0)])
def test_a_drain_that_finishes_during_the_listener_scan_is_stopped(
    native_pooler: tuple[OwnedPooler, str, str],
    force: bool,
    budget: float,
) -> None:
    custodian, pooled, direct = native_pooler
    with contextlib.closing(psycopg.connect(pooled)) as client:
        client.execute("INSERT INTO pooler_stop_receipt VALUES (7)")
        assert not custodian.stop(deadline=Deadline(at=time.monotonic() + 2, timers=SYSTEM_TIMERS))
        assert custodian._listeners() == frozenset()
        client.commit()
        deadline = time.monotonic() + 5
        while custodian.identity.live():
            assert time.monotonic() < deadline, "private pooler did not finish its drain"
            time.sleep(0.01)
        assert custodian._listeners() is None
        assert custodian.stop(
            deadline=Deadline(at=time.monotonic() + budget, timers=SYSTEM_TIMERS), force=force
        )
    with psycopg.connect(direct) as conn:
        assert conn.execute("SELECT value FROM pooler_stop_receipt").fetchone() == (7,)
    assert not custodian.identity.live()


@pytest.mark.parametrize("force_budget", [0.2, -1.0])
def test_explicit_force_can_finish_a_retained_drain(
    native_pooler: tuple[OwnedPooler, str, str], force_budget: float
) -> None:
    custodian, pooled, direct = native_pooler
    with contextlib.closing(psycopg.connect(pooled)) as client:
        client.execute("INSERT INTO pooler_stop_receipt VALUES (99)")
        assert not custodian.stop(deadline=Deadline(at=time.monotonic() + 2, timers=SYSTEM_TIMERS))
        assert custodian.identity.live()
        assert custodian.stop(
            deadline=Deadline(at=time.monotonic() + force_budget, timers=SYSTEM_TIMERS), force=True
        )
        with pytest.raises(psycopg.OperationalError):
            client.execute("SELECT 1")
    with psycopg.connect(direct) as conn:
        assert conn.execute("SELECT count(*) FROM pooler_stop_receipt").fetchone() == (0,)


# meiva:note
# A transaction that would hold a native drain open leaves the pool and its files intact.
def test_a_restart_cannot_replace_a_pooler_holding_a_transaction(
    native_pooler: tuple[OwnedPooler, str, str],
    unit_home: Path,
    capsys: pytest.CaptureFixture[str],
    command_machine: MachineIdentityReader,
) -> None:
    custodian, pooled, direct = native_pooler
    previous = custodian.config.read_bytes()
    previous_users = custodian.config.with_name("userlist.txt").read_bytes()
    with psycopg.connect(pooled) as client:
        client.execute("INSERT INTO pooler_stop_receipt VALUES (5)")
        # meiva:note
        # The hand-written fixture ini differs from the rendered one, so the running pooler is
        # a changed one and bring-up restarts it.
        spec = pooler_spec(
            command_machine,
            listen_port=custodian.port,
            socket_dir=unit_home,
            stop_wait_s=0.5,
        )

        assert pooler.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 1

        error = capsys.readouterr().err
        assert "active or idle transactions" in error and "roll back" in error
        assert custodian.config.read_bytes() == previous
        assert custodian.config.with_name("userlist.txt").read_bytes() == previous_users
        assert not custodian.stop_requested()
        with psycopg.connect(pooled, connect_timeout=2) as fresh:
            assert fresh.execute("SELECT 1").fetchone() == (1,)
        assert custodian.identity.live()
        assert client.execute("SELECT value FROM pooler_stop_receipt").fetchone() == (5,)
        client.commit()
    assert custodian.stop(deadline=Deadline(at=time.monotonic() + 5, timers=SYSTEM_TIMERS))
    with psycopg.connect(direct) as conn:
        assert conn.execute("SELECT value FROM pooler_stop_receipt").fetchone() == (5,)


def test_restart_refusal_preserves_an_operator_pause(
    native_pooler: tuple[OwnedPooler, str, str],
    unit_home: Path,
    capsys: pytest.CaptureFixture[str],
    command_machine: MachineIdentityReader,
) -> None:
    old, pooled, _ = native_pooler
    spec = pooler_spec(command_machine, listen_port=old.port, socket_dir=unit_home)
    previous = old.config.read_bytes()
    admin_dsn = pooled.replace("/test", "/pgbouncer")
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=2) as admin:
        _ = admin.execute("PAUSE")
        paused_state = dict(admin.execute("SHOW STATE").fetchall())
        assert paused_state["active"] == "no" and paused_state["paused"] == "yes"

        assert pooler.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 1

        assert "already suspended/paused" in capsys.readouterr().err
        assert dict(admin.execute("SHOW STATE").fetchall()) == paused_state
    assert old.identity.live() and not old.stop_requested()
    assert old.config.read_bytes() == previous
    assert "RESUME command issued" not in old.config.with_name("pgbouncer.log").read_text()


class _TransactionAfterPoolCheck(ManualTimers):
    def __init__(self, client: psycopg.Connection) -> None:
        super().__init__()
        self.client = client
        self.reads = 0

    def monotonic(self) -> float:
        self.reads += 1
        if self.reads == 5:
            _ = self.client.execute("INSERT INTO pooler_stop_receipt VALUES (17)")
        return super().monotonic()


def _converge_with_deadline(spec: pooler.PoolerSpec, timers: ManualTimers) -> int:
    result: Future[int] = Future()

    def converge() -> None:
        try:
            result.set_result(
                pooler.ensure_pgbouncer(spec, host=real_commands_host(), timers=timers)
            )
        except Exception as error:
            result.set_exception(error)

    Thread(target=converge, daemon=True).start()
    return result.result(timeout=4)


def test_pause_timeout_closes_its_session_resumes_the_old_pool_and_releases_the_lock(
    native_pooler: tuple[OwnedPooler, str, str],
    unit_home: Path,
    capsys: pytest.CaptureFixture[str],
    command_machine: MachineIdentityReader,
) -> None:
    old, pooled, _direct = native_pooler
    spec = pooler_spec(
        command_machine,
        listen_port=old.port,
        socket_dir=unit_home,
        stop_wait_s=0.6,
        ready_wait_s=1,
    )
    ini = old.config.read_bytes()
    users = old.config.with_name("userlist.txt")
    credentials = users.read_bytes()
    with psycopg.connect(pooled) as held:
        assert _converge_with_deadline(spec, _TransactionAfterPoolCheck(held)) == 1
        assert "pause did not finish within the restart deadline" in capsys.readouterr().err
        assert old.identity.live() and not old.stop_requested()
        assert old.config.read_bytes() == ini and users.read_bytes() == credentials
        with psycopg.connect(pooled, connect_timeout=2) as fresh:
            assert fresh.execute("SELECT 1").fetchone() == (1,)
        assert held.execute("SELECT value FROM pooler_stop_receipt").fetchone() == (17,)
        assert pooler.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 1
        assert "active or idle transactions" in capsys.readouterr().err
    log = old.config.with_name("pgbouncer.log").read_text()
    assert "PAUSE command issued" in log and "RESUME command issued" in log
    assert "cancel request for console client" not in log


class _SteppingTimers(ManualTimers):
    def __init__(self, readings: Sequence[float]) -> None:
        super().__init__(start=readings[0])
        self._readings = iter(readings)
        self._last = readings[0]

    def monotonic(self) -> float:
        self._last = next(self._readings, self._last)
        return self._last


# meiva:note
# A restart whose stop budget is spent before the stop reaches the pooler (a busy host spends it on
# the lock and the listener scans, as CI runs 42885952133 and 42946600241 did with 0.5 s) fails the
# call the same way a drain that outlasts the budget does: the clean "could not stop" exit, the
# pooler untouched, no intent recorded, never a TimeoutError out of bring-up. A zero budget is that
# situation without depending on how slow the host is.
def test_a_restart_whose_stop_budget_is_spent_fails_cleanly_and_leaves_the_pooler(
    unit_home: Path,
    capsys: pytest.CaptureFixture[str],
    command_machine: MachineIdentityReader,
) -> None:
    with running_pooler(unit_home) as running:
        spec = pooler_spec(
            command_machine, listen_port=running.port, socket_dir=unit_home, stop_wait_s=0.0
        )

        assert pooler.ensure_pgbouncer(spec, host=real_commands_host(), timers=SYSTEM_TIMERS) == 1

        assert "could not stop the running pooler" in capsys.readouterr().err
        assert running.identity.live()
        assert not (running.directory / "stop-intent.json").exists()
        assert port_preflight.require_listener(running.identity, running.port)


# meiva:note
# When the stop budget is still positive on entry (acquiring the lock and scanning listeners) and
# expires before signalling, the timeout must happen before `stop-intent.json` is written. Writing
# the intent and then timing out before SIGINT wedges every subsequent safe stop behind a phantom
# intent for a pooler that was never signalled (CI random-order run 44969084445).
def test_a_stop_budget_spent_during_listener_scan_leaves_no_intent_and_allows_retry(
    unit_home: Path,
) -> None:
    with running_pooler(unit_home) as running:
        custodian = OwnedPooler.from_config(running.identity, running.directory / "pgbouncer.ini")
        expiring = _SteppingTimers((0.0, 2.0))

        with pytest.raises(TimeoutError, match="stop deadline expired; custody retained"):
            custodian.stop(deadline=Deadline(at=1.0, timers=expiring))

        assert running.identity.live()
        assert not (running.directory / "stop-intent.json").exists()
        custodian.require_accepting()
        assert custodian.stop(deadline=Deadline(at=time.monotonic() + 5, timers=SYSTEM_TIMERS))
        assert not running.identity.live()


def test_a_restart_whose_stop_budget_expires_during_listener_scan_can_still_be_stopped(
    unit_home: Path,
    postgres_access: None,
    capsys: pytest.CaptureFixture[str],
    command_machine: MachineIdentityReader,
) -> None:
    with running_pooler(unit_home, console_password=ADMIN_PASSWORD) as running:
        custodian = OwnedPooler.from_config(running.identity, running.directory / "pgbouncer.ini")
        spec = pooler_spec(
            command_machine, listen_port=running.port, socket_dir=unit_home, stop_wait_s=3.0
        )
        # meiva:note
        # Five readings budget the admin work and two more enter the native stop.
        expiring = _SteppingTimers((0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.0))

        assert pooler.ensure_pgbouncer(spec, host=real_commands_host(), timers=expiring) == 1

        assert "could not stop the running pooler" in capsys.readouterr().err
        assert running.identity.live()
        assert not (running.directory / "stop-intent.json").exists()
        assert port_preflight.require_listener(running.identity, running.port)
        assert custodian.stop(deadline=Deadline(at=time.monotonic() + 5, timers=SYSTEM_TIMERS))
        assert not running.identity.live()


# meiva:note
# The stop records the birth before it signals, so a crash between the record and the signal
# leaves an intent for a pooler that was never told. A retry must never read that as licence to
# signal again: ambiguous delivery never authorizes a retry. The intent here is written by hand
# for the live pooler's birth, exactly as the crashed stop would have left it.
def test_a_recorded_intent_never_authorizes_another_signal(unit_home: Path) -> None:
    with running_pooler(unit_home) as running:
        custodian = OwnedPooler.from_config(running.identity, running.directory / "pgbouncer.ini")
        intent = running.directory / "stop-intent.json"
        intent.write_text(render_intent(_birth_of(running.identity)))

        with pytest.raises(RuntimeError, match="stop was already requested"):
            custodian.require_accepting()
        assert not custodian.stop(
            deadline=Deadline(at=time.monotonic() + 0.3, timers=SYSTEM_TIMERS)
        )

        assert running.identity.live(), "the pooler was never signalled"
        assert port_preflight.require_listener(running.identity, running.port)


def _birth_of(identity: OwnedProcess) -> NativeBirth:
    return native_birth(identity.pid, identity.birth, identity.starttime)


# meiva:note
# An intent recorded for an earlier birth of the same pid names no live process; it must not
# keep this birth from being stopped, and it is replaced by this birth's own.
def test_an_intent_for_an_earlier_birth_does_not_stop_this_one_from_being_stopped(
    unit_home: Path,
) -> None:
    with running_pooler(unit_home) as running:
        custodian = OwnedPooler.from_config(running.identity, running.directory / "pgbouncer.ini")
        intent = running.directory / "stop-intent.json"
        earlier = native_birth(
            running.identity.pid,
            running.identity.birth - 100,
            running.identity.starttime - 100 if running.identity.starttime is not None else None,
        )
        intent.write_text(render_intent(earlier))

        assert custodian.stop(deadline=Deadline(at=time.monotonic() + 5, timers=SYSTEM_TIMERS))

        assert not running.identity.live()
        assert json.loads(intent.read_text()) == json.loads(
            render_intent(_birth_of(running.identity))
        )


# meiva:note
# A stop whose budget is already spent admits no signal: the intent is not even recorded, and
# the pooler keeps serving.
def test_an_expired_stop_budget_never_admits_a_signal(unit_home: Path) -> None:
    with running_pooler(unit_home) as running:
        custodian = OwnedPooler.from_config(running.identity, running.directory / "pgbouncer.ini")

        with pytest.raises(TimeoutError, match="stop deadline expired; custody retained"):
            custodian.stop(deadline=Deadline(at=time.monotonic() - 1, timers=SYSTEM_TIMERS))

        assert running.identity.live()
        assert not (running.directory / "stop-intent.json").exists()
        assert port_preflight.require_listener(running.identity, running.port)


# meiva:note
# A pid that is no longer the recorded birth is none of the stop's business: the identity is
# a real running process whose start identity was altered, and the stop reports it gone
# without signalling it (SIGINT would end it).
def test_a_replaced_pid_is_reported_gone_and_not_signalled(tmp_path: Path) -> None:
    with sleeping_child() as child:
        real = OwnedProcess.capture(psutil.Process(child.pid))
        replaced = OwnedProcess(
            real.pid,
            real.birth + 1,
            real.starttime + 1 if real.starttime is not None else None,
        )
        custodian = OwnedPooler(replaced, 16433, tmp_path / "pgbouncer.ini")

        assert custodian.stop(deadline=Deadline(at=time.monotonic() + 1, timers=SYSTEM_TIMERS))

        assert real.live(), "the process behind the replaced pid was not signalled"
        assert not (tmp_path / "stop-intent.json").exists()


# meiva:note
# A listener on the pooler's port that does not belong to the recorded process refuses before
# any intent is written or signal sent. The recorded process is a real child; the listener is
# this test's own socket.
def test_a_foreign_listener_refuses_before_intent_or_signal(tmp_path: Path) -> None:
    with sleeping_child() as child:
        recorded = OwnedProcess.capture(psutil.Process(child.pid))
        with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as foreign:
            foreign.bind(("127.0.0.1", 0))
            foreign.listen()
            custodian = OwnedPooler(recorded, foreign.getsockname()[1], tmp_path / "pgbouncer.ini")

            with pytest.raises(RuntimeError, match="does not belong"):
                custodian.stop(deadline=Deadline(at=time.monotonic() + 1, timers=SYSTEM_TIMERS))

        assert child.poll() is None, "the recorded process was not signalled"
        assert not (tmp_path / "stop-intent.json").exists()


def test_a_corrupt_stop_intent_cannot_authorize_another_signal(unit_home: Path) -> None:
    with running_pooler(unit_home) as running:
        custodian = OwnedPooler.from_config(running.identity, running.directory / "pgbouncer.ini")
        (running.directory / "stop-intent.json").write_text(json.dumps({"pid": running.pid}))

        with pytest.raises(RuntimeError, match="invalid PgBouncer stop intent"):
            custodian.stop(deadline=Deadline(at=time.monotonic() + 1, timers=SYSTEM_TIMERS))

        assert running.identity.live(), "the pooler was never signalled"
