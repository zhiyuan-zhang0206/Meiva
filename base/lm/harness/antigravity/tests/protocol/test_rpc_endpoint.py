from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

from base.lm.harness.antigravity.rpc import find_process_rpc_server

PEER = Path(__file__).parent.with_name("fake_ports.py")


async def test_the_cli_answers_before_a_server_its_tool_started() -> None:
    """A tool's web server on a lower port must not be taken for the CLI's own endpoint."""
    cli = await asyncio.create_subprocess_exec(
        sys.executable, str(PEER), stdout=asyncio.subprocess.PIPE, start_new_session=True
    )
    try:
        assert cli.stdout is not None
        port = int(await cli.stdout.readline())
        server = await find_process_rpc_server(cli.pid, "token")
        assert server is not None and server.address == f"127.0.0.1:{port}"
    finally:
        os.killpg(cli.pid, signal.SIGKILL)
        _ = await cli.wait()
