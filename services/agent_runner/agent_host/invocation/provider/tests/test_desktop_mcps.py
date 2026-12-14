from __future__ import annotations

import socket
import sys
import tempfile
from pathlib import Path

from base.host.env.agent_env import (
    CHROME_MCP_SOCKET_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    OWNER_SDK_SOCKET_ENV,
)
from services.agent_runner.agent_host.invocation.provider import desktop_mcps


def _bind_unix_socket(path: Path) -> socket.socket:
    path.parent.mkdir(parents=True, exist_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen(1)
    return sock


def test_desktop_mcp_environment_injects_node_run_socket_paths(tmp_path: Path) -> None:
    run_dir = tmp_path / "node" / "run"
    run_dir.mkdir(parents=True)
    owner_sock = run_dir / "owner-sdk.sock"

    env = desktop_mcps.desktop_mcp_environment(owner_sock, {"HOME": str(tmp_path)})
    assert env[CHROME_MCP_SOCKET_ENV] == str(run_dir / "chrome-mcp.9222.sock")
    assert env[COMPUTER_MCP_SOCKET_ENV] == str(run_dir / "computer-mcp.sock")


def test_desktop_mcp_scopes_mount_only_active_sockets_and_never_meiva_owner() -> None:
    with tempfile.TemporaryDirectory(prefix="mh-dm-", dir="/tmp") as td:
        run_dir = Path(td)
        owner_sock = run_dir / "owner-sdk.sock"
        chrome_sock = run_dir / "chrome-mcp.9222.sock"
        computer_sock = run_dir / "computer-mcp.sock"

        empty = desktop_mcps.desktop_mcp_scopes(
            python=Path(sys.executable),
            socket_path=owner_sock,
            environ={OWNER_SDK_SOCKET_ENV: str(owner_sock)},
        )
        assert empty == ()

        s_chrome = _bind_unix_socket(chrome_sock)
        s_comp = _bind_unix_socket(computer_sock)
        try:
            scopes = desktop_mcps.desktop_mcp_scopes(
                python=Path(sys.executable),
                socket_path=owner_sock,
                environ={OWNER_SDK_SOCKET_ENV: str(owner_sock)},
            )
            names = [scope.server.name for scope in scopes]
            assert names == ["chrome", "computer-use"]
            assert "meiva_owner" not in names

            chrome_env = dict(scopes[0].server.env)
            comp_env = dict(scopes[1].server.env)
            assert chrome_env[CHROME_MCP_SOCKET_ENV] == str(chrome_sock)
            assert comp_env[COMPUTER_MCP_SOCKET_ENV] == str(computer_sock)
            assert scopes[0].server.args == ("-m", "services.desktop.browser.mcp_wrapper")
            assert scopes[1].server.args == ("-m", "services.desktop.computer.mcp_wrapper")
        finally:
            s_chrome.close()
            s_comp.close()
