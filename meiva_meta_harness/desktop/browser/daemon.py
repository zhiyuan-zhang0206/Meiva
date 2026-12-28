"""Shared headed Chrome launcher for this host.

Launches a real, headed Chrome with a remote-debugging (CDP) port and a
dedicated persistent profile. Same entry pattern as the other meiva daemons
(`python -m services.<name>.daemon`). On macOS, `.app` bundles are launched
through LaunchServices (`/usr/bin/open -n -g -a`) so TCC attributes the
browser process tree to Chrome itself instead of the daemon's Python
interpreter; other platforms and non-bundle binaries use `spawn_logged` in a
detached session. Agents reach the browser over localhost CDP through the
chrome-devtools-mcp plugin (`--browserUrl`).

Flags (from the launchd unit): `--cdp-port` (default 9222, the fixed `browser` port),
`--chrome-binary` (else the platform default), `--chrome-profile`, and the required launch fact
it hands on to its in-unit `browser-mcp` child. The unit always hosts that child on the shared
Chrome MCP socket derived from the home and CDP port.

The profile lives at `$MEIVA_HOME/chrome-profile/` — dedicated and persistent,
separate from the user's daily Chrome profile (isolated cookie jar; the user
signs it in once). `mkdir(exist_ok=True)` creates it on the first start.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import subprocess
import sys
import urllib.error
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

from loguru import logger

from base.clock import Clock, Timers
from base.clock.system_zone import system_clock
from base.daemon.shutdown import shutdown_signals
from base.host.env.lifecycle import run_bounded, spawn_logged
from base.host.env.port_table import FIXED_PORTS
from base.host.env.process_lifecycle import ProcessKind, SidecarKind
from base.host.env.processes import ProcessHomes, process_environment
from base.host.system.hostport import Host
from base.host.system.probes import browser_incapability, resolve_chrome_binary
from base.paths import chrome_mcp_socket, logs_dir
from base.paths.home import user_home
from meiva_meta_harness.desktop.sidecar_launch import (
    SidecarLaunch,
    add_launch_arguments,
    launch_argv,
    resolve_launch,
)

from . import macos_readiness
from . import profile as browser_profile
from .mcp_companion import McpCompanion, companion_argv
from .orphan import find_cluster_chrome, reap_cluster_chrome
from .probe import cdp_unreachable, cdp_url, fetch_cdp, our_chrome_holds_port
from .profile import profile_dir as profile_dir

_CDP_TIMEOUT_S = 2.0
_WATCH_POLL_S = 0.5
_OPEN_TIMEOUT_S = 15.0
_LAUNCH_APPEAR_TIMEOUT_S = 10.0
PortOccupancy = Literal["launch", "adopt", "refuse", "reap_and_launch"]


class _AppBundleLauncher(Protocol):
    def __call__(
        self,
        app_bundle: Path,
        chrome_flags: Sequence[str],
        /,
        *,
        env: Mapping[str, str],
        log_path: Path,
    ) -> None: ...


def assert_browser_capable(*, host: Host, chrome_binary: str | None = None) -> None:
    """Raise RuntimeError with a precise, actionable message if this machine
    cannot host the shared headed browser. Called by the converge preflight and
    main(). The capability check itself lives in base.host.system.probes
    (browser_incapability); this raises its reason so a launch fails loudly with
    the same wording the user sees in `meiva status`."""
    reason = browser_incapability(chrome_binary, host=host)
    if reason is not None:
        raise RuntimeError(f"meiva-browser: {reason}")


def cdp_reachable(port: int) -> bool:
    """True when a debuggable Chrome answers on this CDP port (`/json/version`
    -> 200). Before launch, a served port means a second Chrome on the same
    profile would collide on the singleton profile lock. main() refuses it.
    """
    url = cdp_url(port)
    try:
        status, _ = fetch_cdp(url, _CDP_TIMEOUT_S)
        return status == 200
    except (urllib.error.URLError, OSError):
        return False


def chrome_args(binary: str, port: int, profile: Path) -> list[str]:
    return [
        binary,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
    ]


# meiva:note
# Return the enclosing `<Name>.app` bundle when `binary` matches `<Name>.app/Contents/MacOS/<exe>`
# (with a non-empty bundle name); otherwise None.
def macos_app_bundle(binary: str) -> Path | None:
    path = Path(binary)
    if path.parent.name != "MacOS" or path.parent.parent.name != "Contents":
        return None
    bundle = path.parent.parent.parent
    if not bundle.name.endswith(".app") or bundle.name == ".app":
        return None
    return bundle


# meiva:note
# Build the LaunchServices invocation for a macOS `.app` bundle: `-n` starts a dedicated instance
# without reusing the user's Chrome, `-g` keeps it in the background, and the inherited closed
# `ProcessKind.CHROME` environment passes through without exposing values on `--env` argv.
def launch_services_argv(
    app_bundle: Path, chrome_flags: Sequence[str], *, log_path: Path
) -> list[str]:
    return [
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
        *chrome_flags,
    ]


# meiva:note
# Launch a macOS Chrome `.app` bundle via LaunchServices so TCC attributes Chrome's process tree
# to Chrome itself rather than this daemon's Python interpreter.
def launch_chrome_via_open(
    app_bundle: Path,
    chrome_flags: Sequence[str],
    *,
    env: Mapping[str, str],
    log_path: Path,
) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    argv = launch_services_argv(app_bundle, chrome_flags, log_path=log_path)
    try:
        result = run_bounded(
            ProcessKind.TOOL,
            argv,
            _OPEN_TIMEOUT_S,
            env=env,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error("meiva-browser LaunchServices launch failed: {}", exc)
        sys.exit(127)
    if result.returncode != 0:
        logger.error(
            "meiva-browser LaunchServices launch exited {}: {}",
            result.returncode,
            result.stderr.strip(),
        )
        sys.exit(127)


# meiva:note
# Wait for a LaunchServices-started Chrome to appear in the process table so startup lag does not
# trigger a false exit in `watch_chrome`.
def wait_for_cluster_chrome(
    profile: Path,
    *,
    timers: Timers,
    timeout_s: float = _LAUNCH_APPEAR_TIMEOUT_S,
    poll_interval_s: float = _WATCH_POLL_S,
    find_chrome: Callable[[Path], list[int]] = find_cluster_chrome,
) -> list[int]:
    deadline = timers.monotonic() + timeout_s
    while True:
        pids = find_chrome(profile)
        if pids:
            return pids
        remaining = deadline - timers.monotonic()
        if remaining <= 0:
            return []
        timers.sleep(min(poll_interval_s, remaining))


# meiva:note
# Launch Chrome in its own session so stopping this keeper unit leaves Chrome running;
# `binary` is the resolved Chrome executable and `args` the internal flags from `chrome_args`.
def spawn_chrome(
    args: list[str], *, env: Mapping[str, str], log_path: Path
) -> subprocess.Popen[bytes]:
    try:
        return spawn_logged(ProcessKind.CHROME, args, log_path, env=env)
    except OSError as exc:
        logger.error("meiva-browser spawn failed: {}", exc)
        sys.exit(127)


# meiva:note
# Pure startup decision for the CDP port check: adopt our cluster's healthy Chrome,
# refuse a foreign Chrome holding the port, reap and relaunch when our holder's CDP
# endpoint is wedged, or launch directly when the port is free.
def plan_port_occupancy(
    *, reachable: bool, holder_pid: int | None, cdp_healthy: bool
) -> PortOccupancy:
    if not reachable:
        return "launch"
    if holder_pid is None:
        return "refuse"
    if cdp_healthy:
        return "adopt"
    return "reap_and_launch"


# meiva:note
# Observe the CDP port and decide how this launch treats it: adopt our healthy cluster Chrome,
# refuse a foreign occupant, reap and relaunch our wedged Chrome, or launch on a free port.
def probe_port_occupancy(cdp_port: int, profile: Path) -> tuple[PortOccupancy, int | None]:
    reachable = cdp_reachable(cdp_port)
    holder = our_chrome_holds_port(cdp_port, profile) if reachable else None
    healthy = (cdp_unreachable(cdp_port).reason is None) if holder is not None else False
    return plan_port_occupancy(reachable=reachable, holder_pid=holder, cdp_healthy=healthy), holder


# meiva:note
# Pure poll decision for watch_chrome: returns None while Chrome is still alive, 0 when
# the keeper unit received SIGTERM/SIGINT, or a non-zero exit code when Chrome exited.
def watch_step(
    *,
    stopping: bool,
    proc_running: bool,
    proc_returncode: int | None,
    cluster_pids: Sequence[int],
) -> int | None:
    if stopping:
        return 0
    if proc_running or cluster_pids:
        return None
    return proc_returncode if proc_returncode else 1


# meiva:note
# Keep the supervised unit alive while this cluster's Chrome runs. Exits 0 on SIGTERM/SIGINT
# without signalling Chrome so `meiva stop --keep-browser`, `meiva restart --keep-browser` and
# daemon replacements leave the browser open; exits non-zero when Chrome exits so
# launchd respawns the sidecar. The in-unit browser-mcp child runs for the same lifetime:
# it is started with this loop, stopped before returning, and its death exits the unit non-zero.
def watch_chrome(
    profile: Path,
    proc: subprocess.Popen[bytes] | None = None,
    *,
    timers: Timers,
    companion: McpCompanion,
    poll_interval_s: float = _WATCH_POLL_S,
    find_chrome: Callable[[Path], list[int]] = find_cluster_chrome,
) -> None:
    stopping = False

    def _handle_stop() -> None:
        nonlocal stopping
        stopping = True

    with shutdown_signals(_handle_stop), contextlib.ExitStack() as cleanup:
        _ = cleanup.callback(companion.stop)
        companion.start()
        while True:
            companion_rc = None if stopping else companion.exit_code()
            if companion_rc is not None:
                logger.error("meiva-browser: in-unit browser-mcp exited ({})", companion_rc)
                sys.exit(companion_rc)
            proc_running = proc is not None and proc.poll() is None
            proc_rc = proc.returncode if proc is not None else None
            decision = watch_step(
                stopping=stopping,
                proc_running=proc_running,
                proc_returncode=proc_rc,
                cluster_pids=() if proc_running else find_chrome(profile),
            )
            if decision is None:
                if proc is not None and proc_running:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=poll_interval_s)
                else:
                    timers.sleep(poll_interval_s)
                continue
            if decision == 0:
                return
            sys.exit(decision)


# meiva:note
# Run the browser daemon startup sequence with explicit host, config, and directory inputs.
def run_browser_daemon(
    *,
    host: Host,
    homes: ProcessHomes,
    cdp_port: int,
    chrome_binary: str | None,
    home: Path,
    profile: Path,
    logs: Path,
    clock: Clock,
    launch: SidecarLaunch,
    readiness_sequence: Iterable[macos_readiness.StartupReadiness] = (),
    poll_interval_s: float = _WATCH_POLL_S,
    probe_occupancy: Callable[[int, Path], tuple[PortOccupancy, int | None]] = (
        probe_port_occupancy
    ),
    companion_factory: Callable[[list[str], Mapping[str, str]], McpCompanion] = McpCompanion,
    launch_app_bundle: _AppBundleLauncher = launch_chrome_via_open,
    find_chrome: Callable[[Path], list[int]] = find_cluster_chrome,
) -> None:
    companion = companion_factory(
        companion_argv(
            python=sys.executable,
            home=home,
            cdp_port=cdp_port,
            socket=chrome_mcp_socket(home, cdp_port),
            launch=launch_argv(launch=launch),
        ),
        process_environment(ProcessKind.BROWSER_COMPANION, environ=host.environ, homes=homes),
    )
    # meiva:note
    # Fail loud BEFORE the log redirect so the reason is visible in the
    # session log — this also guards launchd respawns, not just the first launch.
    assert_browser_capable(host=host, chrome_binary=chrome_binary)
    occupancy, holder = probe_occupancy(cdp_port, profile)
    if occupancy == "adopt":
        logger.info(
            "meiva-browser: adopting running cluster Chrome (pid {}) on CDP port {}",
            holder,
            cdp_port,
        )
        watch_chrome(
            profile,
            None,
            timers=clock,
            poll_interval_s=poll_interval_s,
            companion=companion,
            find_chrome=find_chrome,
        )
        return
    if occupancy == "refuse":
        # meiva:note
        # Pre-redirect stderr surfaces directly in the session log.
        print(  # noqa: T201
            f"meiva-browser: CDP port {cdp_port} already served by another Chrome; "
            f"refusing to start a second instance on {profile}. "
            "If this is a Chrome you launched yourself, quit it before restarting this unit. "
            "The browser service owns this port.",
            file=sys.stderr,
        )
        sys.exit(1)
    if occupancy == "reap_and_launch":
        reap_cluster_chrome(profile)
    binary = resolve_chrome_binary(chrome_binary, host=host)
    # meiva:note
    # `assert_browser_capable` already raised if no binary resolved; this narrows the type.
    if binary is None:
        sys.exit(127)
    # meiva:note
    # On macOS a detached process can see a display while lacking the active GUI
    # login session and Keychain context Chrome needs for encrypted profile data.
    # Wait in this supervised process instead of launching an unusable browser;
    # the daemon stays alive and logs DEGRADED while waiting instead of exiting
    # into a launchd respawn loop.
    macos_readiness.wait_for_browser_startup_readiness(
        timers=clock, readiness_sequence=readiness_sequence
    )
    profile.mkdir(parents=True, exist_ok=True)
    local_state_warning = browser_profile.validate_local_state(profile, now=clock.now().timestamp())
    if local_state_warning is not None:
        logger.warning("meiva-browser: Local State validation warning: {}", local_state_warning)
    chrome_env = process_environment(ProcessKind.CHROME, environ=host.environ, homes=homes)
    log_path = logs / "browser.log"
    flags = chrome_args(binary, cdp_port, profile)
    app_bundle = macos_app_bundle(binary) if host.platform.system == "darwin" else None
    if app_bundle is not None:
        launch_app_bundle(app_bundle, flags[1:], env=chrome_env, log_path=log_path)
        pids = wait_for_cluster_chrome(
            profile,
            timers=clock,
            poll_interval_s=poll_interval_s,
            find_chrome=find_chrome,
        )
        if not pids:
            logger.error(
                "meiva-browser: LaunchServices launched {} but no cluster Chrome appeared on {}",
                app_bundle,
                profile,
            )
            sys.exit(1)
        logger.info(
            "meiva-browser: launched cluster Chrome via LaunchServices ({}, pids {})",
            app_bundle,
            pids,
        )
        watch_chrome(
            profile,
            None,
            timers=clock,
            poll_interval_s=poll_interval_s,
            companion=companion,
            find_chrome=find_chrome,
        )
        return
    proc = spawn_chrome(flags, env=chrome_env, log_path=log_path)
    watch_chrome(
        profile,
        proc,
        timers=clock,
        poll_interval_s=poll_interval_s,
        companion=companion,
        find_chrome=find_chrome,
    )


@dataclass(frozen=True)
class BrowserDaemonArgs:
    launch: SidecarLaunch
    home: Path | None = None
    cdp_port: int | None = None
    chrome_profile: Path | None = None
    chrome_binary: str | None = None


def parse_args(argv: Sequence[str] | None = None) -> BrowserDaemonArgs:
    parser = argparse.ArgumentParser(description="Shared headed Chrome daemon")
    _ = parser.add_argument(
        "--meiva-home", dest="home", type=Path, default=None, help="Meiva data home directory"
    )
    _ = parser.add_argument("--cdp-port", type=int, default=None, help="Override Chrome CDP port")
    _ = parser.add_argument(
        "--chrome-profile", type=Path, default=None, help="Override Chrome user-data directory"
    )
    _ = parser.add_argument(
        "--chrome-binary", type=str, default=None, help="Override Chrome binary"
    )
    add_launch_arguments(parser)
    ns = vars(parser.parse_args(argv))
    try:
        launch = resolve_launch(
            name=ns["machine_name"] if isinstance(ns["machine_name"], str) else ""
        )
    except ValueError as exc:
        parser.error(str(exc))
    return BrowserDaemonArgs(
        launch=launch,
        home=ns["home"] if isinstance(ns["home"], Path) else None,
        cdp_port=ns["cdp_port"] if isinstance(ns["cdp_port"], int) else None,
        chrome_profile=ns["chrome_profile"] if isinstance(ns["chrome_profile"], Path) else None,
        chrome_binary=ns["chrome_binary"] if isinstance(ns["chrome_binary"], str) else None,
    )


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    homes = ProcessHomes.from_environment(os.environ, user_home=user_home())
    home = (homes.meiva_home if args.home is None else args.home.expanduser()).resolve()
    homes = replace(homes, meiva_home=home)
    env = process_environment(
        ProcessKind.SIDECAR, environ=os.environ, homes=homes, sidecar=SidecarKind.BROWSER
    )
    cdp_port = args.cdp_port if args.cdp_port is not None else FIXED_PORTS["browser"]
    profile = (
        args.chrome_profile.expanduser().resolve()
        if args.chrome_profile is not None
        else profile_dir(home)
    )
    run_browser_daemon(
        host=Host.system(environ=env),
        homes=homes,
        cdp_port=cdp_port,
        chrome_binary=args.chrome_binary,
        home=home,
        profile=profile,
        logs=logs_dir(home=home),
        clock=system_clock(env),
        launch=args.launch,
    )


if __name__ == "__main__":
    main()
