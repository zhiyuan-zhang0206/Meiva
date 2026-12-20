"""pty-sessions daemon entry: ``python -m services.agent_runner.pty_sessions.daemon``.

Takes the home's instance lock (a second start exits at once), sweeps what a
previous service left running (`ledger.sweep`), serves the unix socket until
SIGTERM, then closes the sessions still alive.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from base.clock import SYSTEM_TIMERS
from base.host.env.process_lifecycle import ProcessKind, SidecarKind
from base.host.env.processes import ProcessHomes, process_environment
from base.host.system.hostport import process_account
from base.log import logger
from base.log.sinks import add_sink
from base.native_process.os_platform import (
    DAEMON_FD_LIMIT,
    LockTimeoutError,
    file_lock,
    raise_fd_limit,
)
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.paths import run_dir
from base.paths.private_dir import ensure_private_dir
from base.sessions.pty.paths import (
    ledger_path,
    lock_path,
    prepare_service_socket,
    service_socket_path,
)
from base.sessions.pty.socket_dir import UnsafeSocketPathError
from services.agent_runner.pty_sessions import ledger, shutdown_budget
from services.agent_runner.pty_sessions.service import PtyService


def parse_args(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m services.agent_runner.pty_sessions.daemon",
        description="Serve persistent PTY sessions under MEIVA_NODE_HOME.",
    )
    _ = parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    parse_args(argv)
    _, _, user_home = process_account()
    homes = ProcessHomes.from_environment(os.environ, user_home=user_home)
    add_sink(
        sys.stderr,
        format="{time:HH:mm:ss.SSS} <level>{level: <5}</level> {message}",
        level="INFO",
        colorize=False,
    )
    # At launchd's 256 open files only about a hundred sessions (two descriptors each) fit.
    _ = raise_fd_limit(DAEMON_FD_LIMIT)
    home = ensure_private_dir(homes.host_home.resolve())
    run = run_dir(home)
    run.mkdir(parents=True, exist_ok=True)
    try:
        # One service per home, for as long as this process lives: a second start must
        # neither sweep the live service's sessions nor take over its socket.
        with file_lock(lock_path(run), timeout_s=0):
            return _run(run, homes)
    except LockTimeoutError:
        logger.error("another pty-sessions service holds {lock}", lock=lock_path(run))
        return 1


# meiva:note
# Run the pty-sessions service over the home directory.
def _run(run: Path, homes: ProcessHomes) -> int:
    service = PtyService(
        home=homes.host_home,
        homes=homes,
        base_environ=process_environment(
            ProcessKind.SIDECAR,
            sidecar=SidecarKind.PTY_SESSIONS,
            environ=os.environ,
            homes=homes,
        ),
        process_control=SYSTEM_PROCESS_CONTROL,
        timers=SYSTEM_TIMERS,
        pid=os.getpid(),
        now=time.time,
    )
    ledger.sweep(
        ledger_path(run),
        process_control=SYSTEM_PROCESS_CONTROL,
        own_pid=os.getpid(),
        timers=SYSTEM_TIMERS,
    )
    path = service_socket_path(run)
    try:
        prepare_service_socket(path)
    except UnsafeSocketPathError as exc:
        logger.error("{error}", error=exc)
        return 1
    asyncio.run(
        service.serve(
            path,
            hangup_wait_s=shutdown_budget.SHUTDOWN_HANGUP_WAIT_S,
            kill_s=shutdown_budget.SHUTDOWN_KILL_S,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
