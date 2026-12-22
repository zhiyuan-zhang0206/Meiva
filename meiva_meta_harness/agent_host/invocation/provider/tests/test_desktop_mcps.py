from __future__ import annotations

import socket
import sys
import tempfile
from pathlib import Path

from base.host.env.agent_env import (
    CHROME_MCP_SOCKET_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
    MEIVA_HOME_ENV,
)
from base.paths import (
    MCP_SUN_PATH_MAX,
    chrome_mcp_socket,
    computer_mcp_socket,
    ensure_mcp_socket_parent,
)
from meiva import mcps
from meiva_meta_harness.agent_host.invocation.provider import desktop_mcps
from meiva_meta_harness.desktop.browser import mcp_wrapper as browser_wrapper
from meiva_meta_harness.desktop.computer import mcp_wrapper as computer_wrapper


def _bind_unix_socket(path: Path) -> socket.socket:
    path.parent.mkdir(parents=True, exist_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen(1)
    return sock


def test_desktop_mcp_environment_injects_node_run_socket_paths(tmp_path: Path) -> None:
    node_home = tmp_path / "node"
    run_dir = node_home / "run"
    run_dir.mkdir(parents=True)
    host_sock = run_dir / "host-sdk.sock"

    env = desktop_mcps.desktop_mcp_environment(host_sock, {"HOME": str(tmp_path)})
    assert env[CHROME_MCP_SOCKET_ENV] == str(chrome_mcp_socket(node_home, 9222))
    assert env[COMPUTER_MCP_SOCKET_ENV] == str(computer_mcp_socket(node_home))


def test_desktop_mcp_long_node_home_server_client_parity(tmp_path: Path) -> None:
    long_home = tmp_path / ("cutover-" + "z" * 85) / "node-home"
    run_dir = long_home / "run"
    run_dir.mkdir(parents=True)
    host_sock = run_dir / "host-sdk.sock"

    chrome_sock = chrome_mcp_socket(long_home, 9222)
    comp_sock = computer_mcp_socket(long_home)
    assert len(str(chrome_sock).encode("utf-8")) <= MCP_SUN_PATH_MAX
    assert len(str(comp_sock).encode("utf-8")) <= MCP_SUN_PATH_MAX

    ensure_mcp_socket_parent(chrome_sock)
    ensure_mcp_socket_parent(comp_sock)
    s_chrome = _bind_unix_socket(chrome_sock)
    s_comp = _bind_unix_socket(comp_sock)
    try:
        base_env = {
            "HOME": str(tmp_path),
            "OPENAI_API_KEY": "not forwarded",
            "HTTPS_PROXY": "http://proxy.example",
            "MEIVA_AGENT_ID": "01900000-0000-7000-8000-000000000042",
            MEIVA_HOME_ENV: str(long_home),
            HOST_SDK_SOCKET_ENV: str(host_sock),
        }
        injected = desktop_mcps.desktop_mcp_environment(host_sock, base_env)
        assert injected[CHROME_MCP_SOCKET_ENV] == str(chrome_sock)
        assert injected[COMPUTER_MCP_SOCKET_ENV] == str(comp_sock)

        scopes = desktop_mcps.desktop_mcp_scopes(
            python=Path(sys.executable),
            socket_path=host_sock,
            environ=base_env,
        )
        assert [scope.server.name for scope in scopes] == ["chrome", "computer-use"]
        assert dict(scopes[0].server.env)[CHROME_MCP_SOCKET_ENV] == str(chrome_sock)
        assert dict(scopes[1].server.env)[COMPUTER_MCP_SOCKET_ENV] == str(comp_sock)
        for scope in scopes:
            child = dict(scope.server.env)
            assert (
                child["HOME"],
                child["MEIVA_AGENT_ID"],
                child["HTTPS_PROXY"],
                child.get("OPENAI_API_KEY"),
            ) == (
                str(tmp_path),
                "01900000-0000-7000-8000-000000000042",
                "http://proxy.example",
                None,
            )

        assert mcps.direct_desktop_proxy("chrome", base_env) is not None
        assert mcps.direct_desktop_proxy("computer_use", base_env) is not None
        assert (
            browser_wrapper.direct_socket_path(browser_wrapper.parse_args([]), environ=base_env)
            == chrome_sock
        )
        assert (
            computer_wrapper.direct_socket_path(computer_wrapper.parse_args([]), environ=base_env)
            == comp_sock
        )
    finally:
        s_chrome.close()
        s_comp.close()
        chrome_sock.unlink(missing_ok=True)
        comp_sock.unlink(missing_ok=True)


def test_desktop_mcp_scopes_mount_only_active_sockets_and_never_meiva_host() -> None:
    with tempfile.TemporaryDirectory(prefix="mh-dm-", dir="/tmp") as td:
        run_dir = Path(td)
        host_sock = run_dir / "host-sdk.sock"
        chrome_sock = run_dir / "chrome-mcp.9222.sock"
        computer_sock = run_dir / "computer-mcp.sock"

        empty = desktop_mcps.desktop_mcp_scopes(
            python=Path(sys.executable),
            socket_path=host_sock,
            environ={"HOME": td, HOST_SDK_SOCKET_ENV: str(host_sock)},
        )
        assert empty == ()

        s_chrome = _bind_unix_socket(chrome_sock)
        s_comp = _bind_unix_socket(computer_sock)
        try:
            scopes = desktop_mcps.desktop_mcp_scopes(
                python=Path(sys.executable),
                socket_path=host_sock,
                environ={"HOME": td, HOST_SDK_SOCKET_ENV: str(host_sock)},
            )
            names = [scope.server.name for scope in scopes]
            assert names == ["chrome", "computer-use"]
            assert "meiva_host" not in names

            chrome_env = dict(scopes[0].server.env)
            comp_env = dict(scopes[1].server.env)
            assert chrome_env[CHROME_MCP_SOCKET_ENV] == str(chrome_sock)
            assert comp_env[COMPUTER_MCP_SOCKET_ENV] == str(computer_sock)
            assert scopes[0].server.args == ("-m", "meiva_meta_harness.desktop.browser.mcp_wrapper")
            assert scopes[1].server.args == (
                "-m",
                "meiva_meta_harness.desktop.computer.mcp_wrapper",
            )
        finally:
            s_chrome.close()
            s_comp.close()
