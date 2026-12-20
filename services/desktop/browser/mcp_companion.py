"""In-unit Chrome MCP socket child of the browser daemon.

The `browser` unit always hosts `services.desktop.browser.mcp_daemon` as its child on the shared
Chrome MCP Unix socket, so a machine runs one `browser` sidecar instead of `browser` plus
`browser-mcp`. The MCP service runs as a child process (its own asyncio loop and signal handlers
stay untouched); the browser keeper starts it, stops it with the unit, and exits non-zero when it
dies so the supervisor restarts both.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from loguru import logger

from .shutdown_budget import SHUTDOWN_CEILING_S

MCP_MODULE = "services.desktop.browser.mcp_daemon"


def _socket_log_value(argv: Sequence[str]) -> str:
    for index, arg in enumerate(argv):
        if arg == "--socket" and index + 1 < len(argv):
            return argv[index + 1]
    return " ".join(argv)


def companion_argv(
    *, python: str, home: Path, cdp_port: int, socket: Path, launch: Sequence[str] = ()
) -> list[str]:
    """The child's command line; `launch` is the launch flags the browser unit was itself given
    (`sidecar_launch.launch_argv`), handed on unchanged."""
    return [
        python,
        "-m",
        MCP_MODULE,
        "--meiva-home",
        str(home),
        "--cdp-port",
        str(cdp_port),
        "--socket",
        str(socket),
        *launch,
    ]


class McpCompanion:
    """The MCP socket child of one browser unit: started with the keeper loop, stopped with it."""

    def __init__(
        self, argv: list[str], env: Mapping[str, str], *, stop_timeout_s: float = SHUTDOWN_CEILING_S
    ) -> None:
        self._argv = argv
        self._env = env
        self._stop_timeout_s = stop_timeout_s
        self._proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        logger.info(
            "meiva-browser: starting in-unit browser-mcp (--socket {})",
            _socket_log_value(self._argv),
        )
        self._proc = subprocess.Popen(  # noqa: S603
            self._argv, env=self._env, stdin=subprocess.DEVNULL, close_fds=True
        )

    def exit_code(self) -> int | None:
        """None while the child runs; otherwise its exit code, never 0 (an unexpected exit)."""
        if self._proc is None:
            return None
        code = self._proc.poll()
        if code is None:
            return None
        return code or 1

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            _ = proc.wait(timeout=self._stop_timeout_s)
        except subprocess.TimeoutExpired:
            logger.warning("meiva-browser: browser-mcp ignored SIGTERM; killing it")
            proc.kill()
            _ = proc.wait()
