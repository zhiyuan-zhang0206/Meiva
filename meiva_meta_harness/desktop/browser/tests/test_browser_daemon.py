"""meiva_meta_harness.desktop.browser.daemon — capability assertion, arg construction, and the
exec entrypoint. The three-prong capability check (display + Chrome + npx) now
lives in base.host.system.probes.browser_incapability (tested per-prong in
meiva_meta_harness/host/system/tests/test_probes.py); assert_browser_capable is a thin raising
wrapper over it, so these tests patch browser_incapability as bound in the daemon
module. The real exec is not unit-tested (it replaces the process); the testable
surface is the pure helpers, launch ordering, and the POSIX exec path.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest

import meiva_meta_harness.desktop.browser.daemon as bd
from base.clock import Clock, ClockConfig
from base.clock.tests.fakes import system_clock
from base.host.env.processes import ProcessHomes
from base.host.system.hostport import Host
from base.paths import chrome_mcp_socket
from meiva_meta_harness.desktop.browser import session_restore
from meiva_meta_harness.desktop.browser.macos_readiness import StartupReadiness
from meiva_meta_harness.desktop.browser.mcp_companion import McpCompanion
from meiva_meta_harness.desktop.browser.mcp_daemon import parse_args as parse_mcp_args
from meiva_meta_harness.desktop.sidecar_launch import SidecarLaunch
from meiva_meta_harness.host.system.tests.fake_commands import DARWIN_ARM64, fake_host

_COMPANION_CHILD = Path(__file__).with_name("companion_child.py")
_LAUNCH = SidecarLaunch("desk")


def _sleeping_companion(_argv: list[str], env: Mapping[str, str]) -> McpCompanion:
    return McpCompanion([sys.executable, str(_COMPANION_CHILD), "sleep"], env)


class _FakeCompanion:
    def __init__(self, started: list[bool], stopped: list[bool]) -> None:
        self.started = started
        self.stopped = stopped

    def start(self) -> None:
        self.started.append(True)

    def exit_code(self) -> int | None:
        return None

    def stop(self) -> None:
        self.stopped.append(True)


def _recording_companion(
    captured: list[str], started: list[bool], stopped: list[bool]
) -> Callable[[list[str], Mapping[str, str]], McpCompanion]:
    def factory(argv: list[str], _env: Mapping[str, str]) -> McpCompanion:
        captured.extend(argv)
        return cast(McpCompanion, _FakeCompanion(started, stopped))

    return factory


@contextmanager
def _serve_200_once() -> Generator[int]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def _handle() -> None:
            try:
                conn, _addr = server.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.recv(4096)
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
                    )
                except OSError:
                    return

        thread = threading.Thread(target=_handle, daemon=True)
        thread.start()
        try:
            yield port
        finally:
            thread.join(timeout=2.0)


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _capable_host(_chrome_path: Path) -> Host:
    return fake_host(
        platform=DARWIN_ARM64,
        programs={"npx": "/usr/local/bin/npx"},
    )


def test_assert_capable_raises_reason_with_tag() -> None:
    """assert_browser_capable raises the browser_incapability reason, prefixed
    with the meiva-browser tag, so a launch on an incapable host dies loudly with
    the same wording `meiva status` shows."""
    incapable = fake_host(platform=DARWIN_ARM64, programs={})
    with pytest.raises(RuntimeError, match=r"meiva-browser: no npx"):
        bd.assert_browser_capable(host=incapable, chrome_binary="/chrome")


def test_assert_capable_ok_when_capable(tmp_path: Path) -> None:
    chrome = tmp_path / "chrome"
    bd.assert_browser_capable(host=_capable_host(chrome), chrome_binary=str(chrome))


def test_chrome_args_has_debug_port_and_profile(tmp_path: Path) -> None:
    args = bd.chrome_args("/chrome", 9222, tmp_path / "prof")
    assert args[0] == "/chrome"
    assert "--remote-debugging-port=9222" in args
    assert f"--user-data-dir={tmp_path / 'prof'}" in args
    assert "--no-first-run" in args
    assert not any(a.startswith("--headless") for a in args)


# meiva:note
# `run_browser_daemon()` checks capability before launching, then spawns the
# resolved Chrome with the configured port and no automatic page.
@pytest.mark.parametrize("restore", [False, True])
def test_main_asserts_capable_then_execvps_chrome(tmp_path: Path, restore: bool) -> None:
    fake_chrome = tmp_path / "chrome"
    argv_out = tmp_path / "argv.json"
    fake_chrome.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(argv_out)!r}).write_text(json.dumps(sys.argv), encoding='utf-8')\n",
        encoding="utf-8",
    )
    fake_chrome.chmod(0o755)
    if restore:
        session_restore.write(
            tmp_path,
            session_restore.Ledger(
                tabs=(
                    session_restore.Tab(
                        url="https://a.example/",
                        title="",
                        pinned=False,
                        group=None,
                        index=0,
                        window=0,
                    ),
                ),
                captured_at="2026-10-22T00:00:00+00:00",
                layout=False,
                pending=session_restore.PENDING_RESTORE,
                reapply=None,
            ),
        )
    port = _closed_port()
    with pytest.raises(SystemExit) as exc:
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=_capable_host(fake_chrome),
            cdp_port=port,
            chrome_binary=str(fake_chrome),
            home=tmp_path,
            profile=tmp_path / "prof",
            logs=tmp_path,
            clock=system_clock(),
            launch=_LAUNCH,
            readiness_sequence=[StartupReadiness(True)],
            poll_interval_s=0.01,
            companion_factory=_sleeping_companion,
        )
    assert exc.value.code == 1
    captured_args: list[str] = json.loads(argv_out.read_text(encoding="utf-8"))
    assert captured_args[0] == str(fake_chrome)
    assert f"--remote-debugging-port={port}" in captured_args
    # meiva:note
    # The flag is the ledger's decision, and nothing else's.
    assert ("--restore-last-session" in captured_args) is restore
    # meiva:note
    # Even a gateway host with an app port must leave Chrome's first page alone.
    assert len([arg for arg in captured_args if not arg.startswith("--")]) == 1


# meiva:note
# The macOS readiness wait runs before anything is written for the browser: the profile directory
# does not exist while the daemon is still waiting for the GUI login session.
def test_the_readiness_wait_precedes_the_profile_directory(tmp_path: Path) -> None:
    profile = tmp_path / "prof"
    fake_chrome = tmp_path / "chrome"
    fake_chrome.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    fake_chrome.chmod(0o755)

    class ProfileWatchingTimers:
        def __init__(self) -> None:
            self.profile_existed_at_each_sleep: list[bool] = []

        def monotonic(self) -> float:
            return 0.0

        def sleep(self, seconds: float) -> None:
            self.profile_existed_at_each_sleep.append(profile.exists())

        async def asleep(self, seconds: float) -> None:
            self.sleep(seconds)

    timers = ProfileWatchingTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=timers)
    with pytest.raises(SystemExit):
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=_capable_host(fake_chrome),
            cdp_port=_closed_port(),
            chrome_binary=str(fake_chrome),
            home=tmp_path,
            profile=profile,
            logs=tmp_path,
            clock=clock,
            launch=_LAUNCH,
            readiness_sequence=[
                StartupReadiness(False, "no GUI login session"),
                StartupReadiness(True),
            ],
            companion_factory=_sleeping_companion,
        )
    assert timers.profile_existed_at_each_sleep[0] is False
    assert profile.is_dir()


def test_main_propagates_capability_failure(tmp_path: Path) -> None:
    incapable = fake_host(platform=DARWIN_ARM64, programs={})
    with pytest.raises(RuntimeError, match="no npx"):
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=incapable,
            cdp_port=9222,
            chrome_binary="/chrome",
            home=tmp_path,
            profile=tmp_path / "prof",
            logs=tmp_path,
            clock=system_clock(),
            launch=_LAUNCH,
        )


def test_cdp_reachable_true_on_200() -> None:
    with _serve_200_once() as port:
        assert bd.cdp_reachable(port) is True


def test_cdp_reachable_false_on_connection_refused() -> None:
    assert bd.cdp_reachable(_closed_port()) is False


# meiva:note
# A Chrome already on the CDP port makes `run_browser_daemon()` refuse with a
# non-zero exit and never spawn a colliding second Chrome.
def test_main_refuses_when_cdp_port_already_served(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    chrome = tmp_path / "chrome"
    with _serve_200_once() as port, pytest.raises(SystemExit) as exc:
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=_capable_host(chrome),
            cdp_port=port,
            chrome_binary=str(chrome),
            home=tmp_path,
            profile=tmp_path / "chrome-profile",
            logs=tmp_path,
            clock=system_clock(),
            launch=_LAUNCH,
        )
    assert exc.value.code == 1
    assert "already served" in capsys.readouterr().err


# meiva:note
# plan_port_occupancy decides between launching directly, adopting our cluster's healthy
# Chrome, reaping our wedged Chrome before relaunching, or refusing a foreign Chrome.
def test_plan_port_occupancy() -> None:
    assert bd.plan_port_occupancy(reachable=False, holder_pid=None, cdp_healthy=False) == "launch"
    assert bd.plan_port_occupancy(reachable=True, holder_pid=4242, cdp_healthy=True) == "adopt"
    assert (
        bd.plan_port_occupancy(reachable=True, holder_pid=4242, cdp_healthy=False)
        == "reap_and_launch"
    )
    assert bd.plan_port_occupancy(reachable=True, holder_pid=None, cdp_healthy=True) == "refuse"


# meiva:note
# watch_step returns 0 on stop, None while either the spawned handle or a cluster Chrome PID
# is alive, and a non-zero exit code once both are gone.
def test_watch_step() -> None:
    assert (
        bd.watch_step(stopping=True, proc_running=True, proc_returncode=None, cluster_pids=[4242])
        == 0
    )
    assert (
        bd.watch_step(stopping=False, proc_running=True, proc_returncode=None, cluster_pids=[])
        is None
    )
    assert (
        bd.watch_step(stopping=False, proc_running=False, proc_returncode=0, cluster_pids=[4242])
        is None
    )
    assert (
        bd.watch_step(stopping=False, proc_running=False, proc_returncode=0, cluster_pids=[]) == 1
    )
    assert (
        bd.watch_step(stopping=False, proc_running=False, proc_returncode=2, cluster_pids=[]) == 2
    )


# meiva:note
# SIGTERM to the keeper unit must exit watch_chrome cleanly (no SystemExit) and leave the
# detached child process running in its own session.
def test_watch_chrome_exits_zero_on_sigterm_without_killing_browser(tmp_path: Path) -> None:
    child_script = tmp_path / "keep_alive.py"
    child_script.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, time\n"
        "time.sleep(0.05)\n"
        "os.kill(os.getppid(), signal.SIGTERM)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    child_script.chmod(0o755)
    proc = bd.spawn_chrome([str(child_script)], env={}, log_path=tmp_path / "browser.log")
    try:
        assert os.getsid(proc.pid) == proc.pid
        bd.watch_chrome(
            tmp_path,
            proc,
            timers=system_clock(),
            poll_interval_s=0.01,
            companion=_sleeping_companion([], {}),
        )
        assert proc.poll() is None
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# meiva:note
# When the child exits on its own and no cluster Chrome remains on the profile, watch_chrome
# exits non-zero so launchd respawns the browser sidecar.
def test_watch_chrome_exits_nonzero_when_browser_disappears(tmp_path: Path) -> None:
    child_script = tmp_path / "exit_zero.py"
    child_script.write_text(
        f"#!{sys.executable}\nraise SystemExit(0)\n",
        encoding="utf-8",
    )
    child_script.chmod(0o755)
    proc = bd.spawn_chrome([str(child_script)], env={}, log_path=tmp_path / "browser.log")
    with pytest.raises(SystemExit) as exc:
        bd.watch_chrome(
            tmp_path,
            proc,
            timers=system_clock(),
            poll_interval_s=0.01,
            companion=_sleeping_companion([], {}),
        )
    assert exc.value.code == 1


def test_chrome_args_restores_the_last_session_only_on_request(tmp_path: Path) -> None:
    plain = bd.chrome_args("/chrome", 9222, tmp_path / "prof")
    assert "--restore-last-session" not in plain
    restoring = bd.chrome_args("/chrome", 9222, tmp_path / "prof", restore_last_session=True)
    assert restoring[-1] == "--restore-last-session"


def test_fresh_launch_hosts_the_mcp_child_on_the_derived_socket(tmp_path: Path) -> None:
    port = _closed_port()
    fake_chrome = tmp_path / "chrome"
    fake_chrome.write_text(
        f"#!{sys.executable}\nimport time\ntime.sleep(0.3)\nraise SystemExit(0)\n",
        encoding="utf-8",
    )
    fake_chrome.chmod(0o755)
    captured: list[str] = []
    started: list[bool] = []
    stopped: list[bool] = []
    with pytest.raises(SystemExit) as exc:
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=_capable_host(fake_chrome),
            cdp_port=port,
            chrome_binary=str(fake_chrome),
            home=tmp_path,
            profile=tmp_path / "prof",
            logs=tmp_path,
            clock=system_clock(),
            launch=_LAUNCH,
            readiness_sequence=[StartupReadiness(True)],
            poll_interval_s=0.01,
            companion_factory=_recording_companion(captured, started, stopped),
        )
    assert exc.value.code == 1
    assert started == [True]
    assert stopped == [True]
    assert captured[1:3] == ["-m", "meiva_meta_harness.desktop.browser.mcp_daemon"]
    parsed = parse_mcp_args(captured[3:])
    assert parsed.socket == chrome_mcp_socket(tmp_path, port)
    assert parsed.cdp_port == port
    assert parsed.machine_name == "desk"


def test_adopt_launch_hosts_the_mcp_child_on_the_derived_socket(tmp_path: Path) -> None:
    port = _closed_port()
    fake_chrome = tmp_path / "chrome"
    chrome_marker = tmp_path / "chrome-ran"
    fake_chrome.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        f"Path({str(chrome_marker)!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    fake_chrome.chmod(0o755)
    captured: list[str] = []
    started: list[bool] = []
    stopped: list[bool] = []
    with pytest.raises(SystemExit) as exc:
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=_capable_host(fake_chrome),
            cdp_port=port,
            chrome_binary=str(fake_chrome),
            home=tmp_path,
            profile=tmp_path / "prof",
            logs=tmp_path,
            clock=system_clock(),
            launch=_LAUNCH,
            poll_interval_s=0.01,
            probe_occupancy=lambda _port, _profile: ("adopt", 4242),
            companion_factory=_recording_companion(captured, started, stopped),
        )
    assert exc.value.code == 1
    assert started == [True]
    assert stopped == [True]
    assert not chrome_marker.exists()
    parsed = parse_mcp_args(captured[3:])
    assert parsed.socket == chrome_mcp_socket(tmp_path, port)
    assert parsed.cdp_port == port
    assert parsed.machine_name == "desk"
