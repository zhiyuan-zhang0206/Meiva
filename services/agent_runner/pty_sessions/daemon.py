"""pty-sessions daemon entry: ``python -m services.agent_runner.pty_sessions.daemon``.

Takes the home's instance lock (a second start exits at once), sweeps what a
previous service left running (`ledger.sweep`), serves the unix socket until
SIGTERM, then closes the sessions still alive.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import random
import resource
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path

from base.clock import SYSTEM_TIMERS
from base.host.boundary.untyped import object_of
from base.log import logger
from base.log.sinks import add_sink
from base.native_process import child_env
from base.native_process.os_platform import LockTimeoutError, file_lock
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.paths import meiva_home, run_dir
from base.paths.private_dir import ensure_private_dir
from base.sessions.pty.paths import fallback_dir, ledger_path, lock_path, service_socket_path
from services.agent_runner.pty_sessions import ledger, shutdown_budget
from services.agent_runner.pty_sessions.service import PtyService

# The macOS launchd default soft limit (256) holds a hundred sessions at two
# descriptors each; ask for the hard limit, capped at what every platform accepts.
_NOFILE_TARGET = 10240


def _raise_nofile_limit() -> None:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = _NOFILE_TARGET if hard == resource.RLIM_INFINITY else min(hard, _NOFILE_TARGET)
    if soft < wanted:
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))


def _own_fallback_dir(directory: Path) -> bool:
    """Create the owner-only directory a too-long socket path lives in; False when it is not ours."""
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        logger.error("{directory} is not an owner-only directory of this user", directory=directory)
        return False
    return True


def parse_args(argv: Sequence[str] | None = None) -> Path | None:
    parser = argparse.ArgumentParser(
        prog="python -m services.agent_runner.pty_sessions.daemon",
        description="Serve persistent PTY sessions for a Meiva home directory.",
    )
    _ = parser.add_argument(
        "--home",
        type=Path,
        default=None,
        help="Node home directory (defaults to MEIVA_HOME / ~/.meiva).",
    )
    parsed = parser.parse_args(argv)
    raw = object_of(getattr, parsed, "home")
    return raw if isinstance(raw, Path) else None


def main(argv: Sequence[str] | None = None) -> int:
    explicit_home = parse_args(argv)
    add_sink(
        sys.stderr,
        format="{time:HH:mm:ss.SSS} <level>{level: <5}</level> {message}",
        level="INFO",
        colorize=False,
    )
    _raise_nofile_limit()
    home = (
        ensure_private_dir(explicit_home.expanduser().resolve())
        if explicit_home is not None
        else meiva_home()
    )
    run = run_dir(home)
    run.mkdir(parents=True, exist_ok=True)
    try:
        # One service per home, for as long as this process lives: a second start must
        # neither sweep the live service's sessions nor take over its socket.
        with file_lock(lock_path(run), timeout_s=0):
            return _run(run, home)
    except LockTimeoutError:
        logger.error("another pty-sessions service holds {lock}", lock=lock_path(run))
        return 1


# meiva:note
# Run the pty-sessions service over the home directory.
def _run(run: Path, home: Path) -> int:
    service = PtyService(
        home=home,
        base_environ=child_env.inherited_process_env(),
        process_control=SYSTEM_PROCESS_CONTROL,
        timers=SYSTEM_TIMERS,
        pid=os.getpid(),
        host_generation=uuid.uuid4().hex,
        now=time.time,
        rng=random.Random(),  # noqa: S311
    )
    ledger.sweep(
        ledger_path(run),
        process_control=SYSTEM_PROCESS_CONTROL,
        own_pid=os.getpid(),
        timers=SYSTEM_TIMERS,
    )
    path = service_socket_path(run)
    if path.parent == fallback_dir() and not _own_fallback_dir(path.parent):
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
