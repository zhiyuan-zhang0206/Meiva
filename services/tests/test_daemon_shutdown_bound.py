# meiva:note
# Real child-process regressions: sidecars exit within the SIGTERM bound when
# an executor job is wedged or a health connection is being detached.
#
# 2026-09-18 (task #3940): a daemon's smooth stop SIGTERM'd it while a routine
# multi-minute ``asyncio.to_thread`` scan was in flight.
# ``asyncio.run``'s close awaits ``shutdown_default_executor``, capped by CPython
# at ``THREAD_JOIN_TIMEOUT`` (300 s) — thirty times root's 10 s TERM window
# for a daemon — and interpreter teardown then joins a still-running
# worker with no bound at all (measured: a ``shutdown(wait=False)`` worker is
# still joined at exit). The exit lost that race by ~2 s and the unit stood
# half-stopped until the watchdog respawned it. Task #4222's sweep-A migrated
# this daemon family — watchdog, memory_indexer, heartbeat,
# events_maintenance, memory_search — to the sibling daemons' established shape
# (``asyncio.Runner`` + an explicit cancellation drain + a hard exit that skips
# teardown; see ``services/agent_runner/agent_ops/daemon.py``, ``services/backup/scheduler/daemon.py``),
# and these regressions lock the property in per daemon.
#
# Each child runs the production ``main()`` — signal wiring included — with
# ``run()`` swapped for a wedge-shaped surrogate: one default-executor job that
# never finishes (that daemon's in-flight check / reconcile / scan, which is what
# holds the loop's executor at SIGTERM) plus a cancellable main task whose
# ``finally`` records that the explicit drain ran. The parent asserts the bounded
# exit and the cleanup marker, with its own kill deadline so a blocked
# shutdown fails the test instead of hanging the suite. The health variant
# also sends SIGTERM at detach while a real health server is closing a socket.

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
import urllib.request
from asyncio.constants import THREAD_JOIN_TIMEOUT
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import IO, Any, cast

import pytest

from base.daemon.health import start_health_server, stop_health_server
from base.host.tests.daemon_shutdown_child import send_sigterm_on_health_detach
from base.native_process.loaded_commit import LoadedCommit
from base.paths import meiva_home

_REPO_ROOT = Path(__file__).resolve().parents[2]

_MARKERS_ENV = "DAEMON_SHUTDOWN_TEST_MARKERS"
_CASE_ENV = "DAEMON_SHUTDOWN_TEST_CASE"
_DETACH_ENV = "DAEMON_SHUTDOWN_TEST_HEALTH_DETACH"
_HOLD_CLEANUP_ENV = "DAEMON_SHUTDOWN_TEST_HOLD_CLEANUP"

# The child must exit within this bound of SIGTERM — small enough to separate a
# bounded exit from a join-stalled one, and far below the stop budget the bound
# exists to protect. _KILL_SLACK_S sits above it so the old shape surfaces as a
# failed assertion carrying the child's log, never as a bare pytest hang.
_EXIT_BOUND_S = 10.0
_KILL_SLACK_S = 15.0

# Long enough to outlive any harness deadline: the daemon must exit regardless
# of the job still running.
_WEDGE_SECONDS = 600.0


@dataclass(frozen=True)
class _DaemonCase:
    """One daemon under the family-wide bounded-exit contract.

    ``interrupt_line`` is the stop log line its ``main()`` writes on the signal
    path (the daemon logs through stdlib ``logging``, so plain substrings).
    ``argv`` feeds daemons whose ``main()`` parses arguments (watchdog roles).
    """

    module: str
    interrupt_line: str


_CASES: dict[str, _DaemonCase] = {
    "pg_backup": _DaemonCase(
        module="services.backup.scheduler.daemon",
        interrupt_line="[pg-backup] interrupted, shutting down",
    ),
    "labeler": _DaemonCase(
        module="services.derived.labeler.daemon",
        interrupt_line="[labeler] interrupted, shutting down",
    ),
    "delivery_watchdog": _DaemonCase(
        module="services.wake.delivery_watchdog.daemon",
        interrupt_line="[delivery] interrupted, shutting down",
    ),
    "memory_indexer": _DaemonCase(
        module="services.derived.memory_indexer.daemon",
        interrupt_line="[indexer] received interrupt, shutting down",
    ),
    "heartbeat": _DaemonCase(
        module="services.wake.heartbeat.daemon",
        interrupt_line="[heartbeat] interrupted, shutting down",
    ),
    "events_maintenance": _DaemonCase(
        module="services.upkeep.events_maintenance.daemon",
        interrupt_line="[events-maintenance] interrupted, shutting down",
    ),
    "memory_search": _DaemonCase(
        module="services.derived.memory_search.daemon",
        interrupt_line="[memory-search] interrupted, shutting down",
    ),
    "ttl_reaper": _DaemonCase(
        module="services.upkeep.ttl_reaper.daemon",
        interrupt_line="[ttl-reaper] interrupted, shutting down",
    ),
    "schedule_manager": _DaemonCase(
        module="services.wake.schedule_manager.daemon",
        interrupt_line="[schedule-manager] interrupted, shutting down",
    ),
}


def _mark(name: str) -> None:
    """Append one marker line — the child-to-parent protocol."""
    with Path(os.environ[_MARKERS_ENV]).open("a", encoding="utf-8") as fh:
        fh.write(f"{name}\n")


def _daemon_module(slug: str) -> ModuleType:
    """The daemon module of one case; every branch is a static import."""
    if slug == "pg_backup":
        from services.backup.scheduler import daemon as pg_backup

        return pg_backup
    if slug == "labeler":
        from services.derived.labeler import daemon as labeler

        return labeler
    if slug == "delivery_watchdog":
        from services.wake.delivery_watchdog import daemon as delivery_watchdog

        return delivery_watchdog
    if slug == "memory_indexer":
        from services.derived.memory_indexer import daemon as memory_indexer

        return memory_indexer
    if slug == "heartbeat":
        from services.wake.heartbeat import daemon as heartbeat

        return heartbeat
    if slug == "events_maintenance":
        from services.upkeep.events_maintenance import daemon as events_maintenance

        return events_maintenance
    if slug == "memory_search":
        from services.derived.memory_search import daemon as memory_search

        return memory_search
    if slug == "ttl_reaper":
        from services.upkeep.ttl_reaper import daemon as ttl_reaper

        return ttl_reaper
    if slug == "schedule_manager":
        from services.wake.schedule_manager import daemon as schedule_manager

        return schedule_manager
    raise ValueError(f"unknown daemon case {slug!r}")


def _run_child() -> None:
    """Child entry: production ``main()`` with a wedge-shaped ``run()``."""
    case = _CASES[os.environ[_CASE_ENV]]
    module: Any = _daemon_module(os.environ[_CASE_ENV])
    assert module.__name__ == case.module

    async def wedge_run(*_args: object, **_kwargs: object) -> None:
        health = None
        if os.environ[_DETACH_ENV] == "1":
            health = await start_health_server(
                "shutdown-test", 0, home=meiva_home(), image=LoadedCommit.capture()
            )
            assert health.sockets
            address = cast(tuple[str, int], health.sockets[0].getsockname())
            send_sigterm_on_health_detach()
            _mark(f"health-port:{address[1]}")
        try:
            # The shape under test: a default-executor job that never finishes
            # (the in-flight check / scan / reconcile), so closing the loop can
            # only be bounded by refusing the executor join.
            asyncio.get_running_loop().run_in_executor(None, time.sleep, _WEDGE_SECONDS)
            _mark("wedge-scheduled")
            _mark("ready")
            while True:
                await asyncio.sleep(0.1)
        finally:
            if health is not None:
                await stop_health_server(health)
            if os.environ[_HOLD_CLEANUP_ENV] == "1":
                release = Path(os.environ[_MARKERS_ENV]).with_suffix(".release")
                _mark("cleanup-started")
                while not release.exists():
                    await asyncio.sleep(0.01)
            _mark("cleanup-ran")

    module.run = wedge_run  # the signal path must still reach this task's cleanup
    module.main()


@dataclass
class _Child:
    proc: subprocess.Popen[bytes]
    markers_path: Path
    log_path: Path
    log_file: IO[bytes]
    terminated_at: float | None = None

    def markers(self) -> str:
        if not self.markers_path.exists():
            return ""
        return self.markers_path.read_text(encoding="utf-8")

    def log_tail(self, limit: int = 8000) -> str:
        if not self.log_path.exists():
            return "(no child output)"
        return self.log_path.read_text(encoding="utf-8", errors="replace")[-limit:]

    def wait_marker(self, name: str, *, timeout_s: float = 90.0) -> None:
        self.wait_for(lambda: name in self.markers(), what=f"marker {name!r}", timeout_s=timeout_s)

    def wait_for(self, predicate: Callable[[], bool], *, what: str, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if predicate():
                return
            if self.proc.poll() is not None:
                pytest.fail(
                    f"daemon child exited before {what} (rc={self.proc.returncode}). "
                    f"Markers: {self.markers()!r}\n{self.log_tail()}"
                )
            time.sleep(0.05)
        self.kill()
        pytest.fail(f"daemon child never reached {what}:\n{self.log_tail()}")

    def terminate(self, stop_signal: signal.Signals = signal.SIGTERM) -> None:
        self.terminated_at = time.monotonic()
        self.proc.send_signal(stop_signal)

    def wait_bounded_exit(self, *, what: str) -> float:
        assert self.terminated_at is not None
        try:
            rc = self.proc.wait(timeout=_EXIT_BOUND_S + _KILL_SLACK_S)
        except subprocess.TimeoutExpired:
            self.kill()
            pytest.fail(
                f"daemon child did not exit within {_EXIT_BOUND_S + _KILL_SLACK_S:.0f}s of "
                f"a stop signal ({what}). "
                f"Markers: {self.markers()!r}\nchild log tail:\n{self.log_tail()}"
            )
        elapsed = time.monotonic() - self.terminated_at
        assert rc in (0, -signal.SIGTERM), (
            f"daemon child exited rc={rc} ({what}):\n{self.log_tail()}"
        )
        assert elapsed < _EXIT_BOUND_S, (
            f"daemon child took {elapsed:.1f}s to exit after the stop signal ({what}); "
            f"bound expected {_EXIT_BOUND_S:.0f}s"
        )
        return elapsed

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            with suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=5)

    def close(self) -> None:
        self.kill()
        self.log_file.close()


def _spawn_child(
    tmp_path: Path, slug: str, *, health_detach: bool = False, hold_cleanup: bool = False
) -> _Child:
    markers_path = tmp_path / "markers.txt"
    log_path = tmp_path / "child.log"
    # The child inherits the suite's provisioned $MEIVA_HOME (machine identity,
    # .env-declared cluster keys, live URL values): a fresh bare home would be
    # treated as a not-yet-installed unit by the boot authority pass, which
    # drops the cluster-scope env keys and plants the placeholder URL.
    env = os.environ.copy()
    env[_MARKERS_ENV] = str(markers_path)
    env[_CASE_ENV] = slug
    env[_DETACH_ENV] = "1" if health_detach else "0"
    env[_HOLD_CLEANUP_ENV] = "1" if hold_cleanup else "0"
    log_file = log_path.open("wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "services.tests.test_daemon_shutdown_bound"],
        cwd=_REPO_ROOT,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    child = _Child(proc=proc, markers_path=markers_path, log_path=log_path, log_file=log_file)
    child.wait_marker("ready")
    return child


@pytest.mark.parametrize(
    "slug", sorted(_CASES.keys() - {"pg_backup", "labeler", "delivery_watchdog"})
)
def test_sigterm_bounded_exit_with_wedged_executor(db_url: str, tmp_path: Path, slug: str) -> None:
    """SIGTERM exits within the bound while a wedged executor job is in flight."""
    # meiva:note
    # The exit bound only matters relative to the stall it separates itself from:
    # assert the relationship, not just the number.
    assert _EXIT_BOUND_S + _KILL_SLACK_S < THREAD_JOIN_TIMEOUT / 5
    case = _CASES[slug]
    child = _spawn_child(tmp_path, slug)
    try:
        child.terminate()
        child.wait_bounded_exit(what=f"{slug} with a wedged executor job")
        assert case.interrupt_line in child.log_tail(), child.log_tail()
        assert "cleanup-ran" in child.markers(), (
            "the cancellation drain did not reach run()'s cleanup"
        )
    finally:
        child.close()


@pytest.mark.parametrize("slug", sorted(_CASES.keys() - {"memory_search"}))
def test_sigterm_during_health_detach_reaches_cleanup(
    db_url: str, tmp_path: Path, slug: str
) -> None:
    child = _spawn_child(tmp_path, slug, health_detach=True)
    try:
        port = next(
            line.split(":")[1]
            for line in child.markers().splitlines()
            if line.startswith("health-port:")
        )
        child.terminated_at = time.monotonic()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as health:
            assert health.status == 200
        child.wait_bounded_exit(what=f"{slug} closing a health connection")
        assert child.proc.returncode == 0, child.log_tail()
        assert _CASES[slug].interrupt_line in child.log_tail(), child.log_tail()
        assert "cleanup-ran" in child.markers(), child.log_tail()
    finally:
        child.close()


@pytest.mark.parametrize("slug", sorted(_CASES.keys() - {"memory_search"}))
@pytest.mark.parametrize(
    ("first", "repeat"),
    [
        (signal.SIGTERM, signal.SIGINT),
        (signal.SIGTERM, signal.SIGTERM),
        (signal.SIGINT, signal.SIGTERM),
    ],
    ids=["term-int", "term-term", "int-term"],
)
def test_signal_during_cleanup_does_not_interrupt_it(
    db_url: str, tmp_path: Path, slug: str, first: signal.Signals, repeat: signal.Signals
) -> None:
    child = _spawn_child(tmp_path, slug, hold_cleanup=True)
    try:
        child.terminate(first)
        child.wait_marker("cleanup-started", timeout_s=5.0)
        receipt = f"received {repeat.name}"
        before = child.log_tail().count(receipt)
        child.proc.send_signal(repeat)
        child.wait_for(
            lambda: child.log_tail().count(receipt) > before,
            what=f"receipt of {repeat.name} while cleanup is held",
            timeout_s=5.0,
        )
        assert "cleanup-ran" not in child.markers()
        child.markers_path.with_suffix(".release").touch()
        child.wait_bounded_exit(what=f"{slug} cleanup after {repeat.name}")
        assert child.proc.returncode == 0, child.log_tail()
        assert "cleanup-ran" in child.markers(), child.log_tail()
    finally:
        child.close()


if __name__ == "__main__":
    _run_child()
