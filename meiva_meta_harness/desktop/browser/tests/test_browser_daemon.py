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
import random
import socket
import sys
import threading
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest

import meiva_meta_harness.desktop.browser.daemon as bd
from base.clock import Clock, ClockConfig
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.processes import ProcessHomes
from base.host.env.tests import port_lease
from base.host.system.hostport import Host
from base.paths import chrome_mcp_socket
from meiva_meta_harness.desktop.browser.macos_readiness import StartupReadiness
from meiva_meta_harness.desktop.browser.mcp_companion import McpCompanion
from meiva_meta_harness.desktop.browser.mcp_daemon import parse_args as parse_mcp_args
from meiva_meta_harness.desktop.sidecar_launch import SidecarLaunch
from meiva_meta_harness.host.system.tests.fake_commands import DARWIN_ARM64, LINUX_X86, fake_host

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
        addr = object_of(server.getsockname)
        assert isinstance(addr, tuple) and isinstance(addr[1], int)
        port = addr[1]

        def _handle() -> None:
            try:
                conn = server.accept()[0]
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
    return port_lease.lease_ports(1, rng=random.SystemRandom())[0]


def _capable_host(_chrome_path: Path) -> Host:
    return fake_host(
        platform=DARWIN_ARM64,
        programs={"npx": "/usr/local/bin/npx"},
    )


# meiva:note
# `run_browser_daemon()` checks capability before launching, then spawns the
# resolved Chrome with the configured port and no automatic page.
def test_main_asserts_capable_then_execvps_chrome(tmp_path: Path) -> None:
    fake_chrome = tmp_path / "chrome"
    argv_out = tmp_path / "argv.json"
    fake_chrome.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(argv_out)!r}).write_text(json.dumps(sys.argv), encoding='utf-8')\n",
        encoding="utf-8",
    )
    fake_chrome.chmod(0o755)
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
    raw_args = object_of(json.loads, argv_out.read_text(encoding="utf-8"))
    assert is_object_list(raw_args)
    captured_args = [arg for arg in raw_args if isinstance(arg, str)]
    assert len(captured_args) == len(raw_args)
    assert captured_args[0] == str(fake_chrome)
    assert f"--remote-debugging-port={port}" in captured_args
    # meiva:note
    assert "--restore-last-session" not in captured_args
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


@pytest.mark.parametrize(
    ("binary", "expected"),
    [
        (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            Path("/Applications/Google Chrome.app"),
        ),
        (
            "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
            Path("/Applications/Google Chrome Canary.app"),
        ),
        (
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            Path("/Applications/Chromium.app"),
        ),
        ("/usr/bin/google-chrome", None),
        ("/opt/browsers/chrome", None),
        ("/.app/Contents/MacOS/x", None),
        ("/Applications/Google Chrome.app/Contents/Frameworks/Helper", None),
        ("/Applications/Google Chrome.app/MacOS/Google Chrome", None),
        ("/Applications/Google Chrome.app/Contents/MacOS/", None),
        ("", None),
    ],
)
def test_macos_app_bundle(binary: str, expected: Path | None) -> None:
    assert bd.macos_app_bundle(binary) == expected


def test_launch_services_argv_preserves_flags_and_omits_binary(tmp_path: Path) -> None:
    app_bundle = Path("/Applications/Google Chrome.app")
    log_path = tmp_path / "browser.log"
    flags = bd.chrome_args(
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        9222,
        tmp_path / "prof",
    )[1:]
    argv = bd.launch_services_argv(app_bundle, flags, log_path=log_path)
    assert argv == [
        "/usr/bin/open",
        "-n",
        "-g",
        "-a",
        str(app_bundle),
        "--stdin",
        os.devnull,
        "--stdout",
        str(log_path),
        "--stderr",
        str(log_path),
        "--args",
        *flags,
    ]
    assert "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" not in argv


class _SteppingTimers:
    def __init__(self, step_s: float = 0.5) -> None:
        self.now = 0.0
        self.step_s = step_s
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def asleep(self, seconds: float) -> None:
        self.sleep(seconds)


def test_wait_for_cluster_chrome_hits_immediately_retries_and_times_out(tmp_path: Path) -> None:
    immediate = _SteppingTimers()
    assert bd.wait_for_cluster_chrome(
        tmp_path,
        timers=immediate,
        timeout_s=2.0,
        poll_interval_s=0.5,
        find_chrome=lambda _p: [101],
    ) == [101]
    assert immediate.sleeps == []

    retries = _SteppingTimers()
    attempts = 0

    def _appear_on_third(_p: Path) -> list[int]:
        nonlocal attempts
        attempts += 1
        return [202] if attempts == 3 else []

    assert bd.wait_for_cluster_chrome(
        tmp_path,
        timers=retries,
        timeout_s=2.0,
        poll_interval_s=0.5,
        find_chrome=_appear_on_third,
    ) == [202]
    assert attempts == 3
    assert retries.sleeps == [0.5, 0.5]

    timeout = _SteppingTimers()
    assert (
        bd.wait_for_cluster_chrome(
            tmp_path,
            timers=timeout,
            timeout_s=1.2,
            poll_interval_s=0.5,
            find_chrome=lambda _p: [],
        )
        == []
    )
    assert timeout.sleeps == [0.5, 0.5, pytest.approx(0.2)]


def _make_fake_app_binary(tmp_path: Path) -> tuple[Path, Path]:
    app_bundle = tmp_path / "Google Chrome.app"
    exe = app_bundle / "Contents" / "MacOS" / "Google Chrome"
    exe.parent.mkdir(parents=True)
    _ = exe.write_text(f"#!{sys.executable}\nraise SystemExit(0)\n", encoding="utf-8")
    exe.chmod(0o755)
    return app_bundle, exe


def test_darwin_app_bundle_launches_via_launch_services_and_watches_by_profile(
    tmp_path: Path,
) -> None:
    app_bundle, exe = _make_fake_app_binary(tmp_path)
    port = _closed_port()
    profile = tmp_path / "prof"
    launched: list[tuple[Path, tuple[str, ...], Path, Mapping[str, str]]] = []
    captured: list[str] = []
    started: list[bool] = []
    stopped: list[bool] = []

    def _fake_launch(
        bundle: Path,
        flags: Sequence[str],
        *,
        env: Mapping[str, str],
        log_path: Path,
    ) -> None:
        launched.append((bundle, tuple(flags), log_path, env))

    # First call is wait_for_cluster_chrome (returns PID); second call is watch_chrome (exits).
    poll_results: list[list[int]] = [[4242], []]

    def _find_chrome(_profile: Path) -> list[int]:
        return poll_results.pop(0) if poll_results else []

    with pytest.raises(SystemExit) as exc:
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=_capable_host(exe),
            cdp_port=port,
            chrome_binary=str(exe),
            home=tmp_path,
            profile=profile,
            logs=tmp_path,
            clock=system_clock(),
            launch=_LAUNCH,
            readiness_sequence=[StartupReadiness(True)],
            poll_interval_s=0.01,
            companion_factory=_recording_companion(captured, started, stopped),
            launch_app_bundle=_fake_launch,
            find_chrome=_find_chrome,
        )
    assert exc.value.code == 1
    assert started == [True]
    assert stopped == [True]
    assert len(launched) == 1
    got_bundle, got_flags, got_log, _got_env = launched[0]
    assert got_bundle == app_bundle
    assert got_log == tmp_path / "browser.log"
    assert str(exe) not in got_flags
    assert f"--remote-debugging-port={port}" in got_flags
    assert f"--user-data-dir={profile}" in got_flags


def test_darwin_app_bundle_exits_nonzero_when_launch_services_fails(tmp_path: Path) -> None:
    _app_bundle, exe = _make_fake_app_binary(tmp_path)

    def _failing_launch(
        _bundle: Path,
        _flags: Sequence[str],
        *,
        env: Mapping[str, str],
        log_path: Path,
    ) -> None:
        raise SystemExit(127)

    with pytest.raises(SystemExit) as exc:
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=_capable_host(exe),
            cdp_port=_closed_port(),
            chrome_binary=str(exe),
            home=tmp_path,
            profile=tmp_path / "prof",
            logs=tmp_path,
            clock=system_clock(),
            launch=_LAUNCH,
            readiness_sequence=[StartupReadiness(True)],
            poll_interval_s=0.01,
            companion_factory=_sleeping_companion,
            launch_app_bundle=_failing_launch,
        )
    assert exc.value.code == 127


def test_darwin_app_bundle_exits_one_when_chrome_never_appears(tmp_path: Path) -> None:
    _app_bundle, exe = _make_fake_app_binary(tmp_path)
    timers = _SteppingTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=timers)
    launched: list[Path] = []
    started: list[bool] = []
    stopped: list[bool] = []

    def _noop_launch(
        bundle: Path,
        _flags: Sequence[str],
        *,
        env: Mapping[str, str],
        log_path: Path,
    ) -> None:
        launched.append(bundle)

    with pytest.raises(SystemExit) as exc:
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=_capable_host(exe),
            cdp_port=_closed_port(),
            chrome_binary=str(exe),
            home=tmp_path,
            profile=tmp_path / "prof",
            logs=tmp_path,
            clock=clock,
            launch=_LAUNCH,
            readiness_sequence=[StartupReadiness(True)],
            poll_interval_s=2.0,
            companion_factory=_recording_companion([], started, stopped),
            launch_app_bundle=_noop_launch,
            find_chrome=lambda _profile: [],
        )
    assert exc.value.code == 1
    assert len(launched) == 1
    assert started == []
    assert stopped == []


def test_linux_skips_launch_services_even_for_app_bundle_path(tmp_path: Path) -> None:
    _app_bundle, exe = _make_fake_app_binary(tmp_path)
    argv_out = tmp_path / "linux-argv.json"
    _ = exe.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(argv_out)!r}).write_text(json.dumps(sys.argv), encoding='utf-8')\n",
        encoding="utf-8",
    )
    exe.chmod(0o755)
    linux_host = fake_host(
        platform=LINUX_X86,
        programs={"npx": "/usr/local/bin/npx"},
        environ={"DISPLAY": ":0"},
    )
    called_open: list[Path] = []

    def _unexpected_open(
        bundle: Path,
        _flags: Sequence[str],
        *,
        env: Mapping[str, str],
        log_path: Path,
    ) -> None:
        called_open.append(bundle)

    with pytest.raises(SystemExit) as exc:
        bd.run_browser_daemon(
            homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
            host=linux_host,
            cdp_port=_closed_port(),
            chrome_binary=str(exe),
            home=tmp_path,
            profile=tmp_path / "prof",
            logs=tmp_path,
            clock=system_clock(),
            launch=_LAUNCH,
            readiness_sequence=[StartupReadiness(True)],
            poll_interval_s=0.01,
            companion_factory=_sleeping_companion,
            launch_app_bundle=_unexpected_open,
        )
    assert exc.value.code == 1
    assert called_open == []
    assert argv_out.exists()
    raw_args = object_of(json.loads, argv_out.read_text(encoding="utf-8"))
    assert is_object_list(raw_args)
    assert raw_args[0] == str(exe)
