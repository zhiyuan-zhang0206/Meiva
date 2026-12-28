from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import psutil

from base.lm.harness.session.mcp_server import StdioMcpServer
from base.native_process.ownership import process_argv


# meiva:note
# The configured servers that do not run below the CLI. `agy` starts the servers of a session before
# it answers the setup request and keeps each one it mounted as its child. It reports nowhere that a
# server did not start, ended or failed its handshake (agy 1.6.4), so the missing process is the only sign.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
def unmounted_servers(pid: int, servers: Sequence[StdioMcpServer]) -> tuple[str, ...]:
    try:
        children = psutil.Process(pid).children(recursive=True)
    except (psutil.Error, OSError):
        return ()
    running = [_argv(child) for child in children]
    return tuple(
        server.name for server in servers if not any(_runs(server, argv) for argv in running)
    )


def _argv(process: psutil.Process) -> tuple[str, ...]:
    try:
        return tuple(process_argv(process))
    except (psutil.Error, OSError):
        return ()


def _runs(server: StdioMcpServer, argv: tuple[str, ...]) -> bool:
    # An interpreter can start itself again under another path; its arguments stay the same.
    if server.args:
        return argv[-len(server.args) :] == server.args
    return bool(argv) and Path(argv[-1]).name == server.command.name
