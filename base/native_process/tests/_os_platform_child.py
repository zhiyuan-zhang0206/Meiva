"""Fresh-interpreter probes of ``base.native_process.os_platform``; never imported by a production entry.

Run as ``python [-I] _os_platform_child.py <scenario> [repo-root]``.
"""

from __future__ import annotations

import sys
import time


def pipe_stdout_streams_before_exit() -> None:
    sys.path.insert(0, sys.argv[2])
    from base.native_process.os_platform import ensure_line_buffered_stdio

    ensure_line_buffered_stdio()
    sys.stdout.write("[update] header\n")
    time.sleep(30)


def raises_launchd_fd_limit() -> None:
    """Start at launchd's 256 open files and print the soft limit `raise_fd_limit` leaves."""
    import resource

    sys.path.insert(0, sys.argv[2])
    from base.native_process.os_platform import DAEMON_FD_LIMIT, raise_fd_limit

    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
    reported = raise_fd_limit(DAEMON_FD_LIMIT)
    in_force = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    sys.stdout.write(f"{reported} {in_force} {raise_fd_limit(128)}\n")


SCENARIOS = {
    "pipe_stdout_streams_before_exit": pipe_stdout_streams_before_exit,
    "raises_launchd_fd_limit": raises_launchd_fd_limit,
}

if __name__ == "__main__":
    SCENARIOS[sys.argv[1]]()
