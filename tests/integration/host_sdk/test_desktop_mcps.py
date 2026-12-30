from __future__ import annotations

import json
import socket
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from stat import S_IXUSR
from uuid import UUID

import pytest

from base.api_contracts.host.desktop.shared_computer import shared_computer_rule
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import (
    CHROME_MCP_SOCKET_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
    MEIVA_HOME_ENV,
)
from base.lm.harness.claude.options import build_cli_args
from base.lm.harness.session.acp.transport import StdioMcpToolScope
from base.lm.harness.session.mcp_server import StdioMcpServer
from base.paths import (
    MCP_SUN_PATH_MAX,
    chrome_mcp_socket,
    computer_mcp_socket,
    ensure_mcp_socket_parent,
)
from meiva import mcps
from mmhr.agent_host.invocation.provider import desktop_mcps
from mmhr.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.provider.session_open import (
    agy_sdk_note,
    open_host_claude_session,
    open_host_codex_session,
)
from mmhr.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings

_AGENT = UUID("01900000-0000-7000-8000-000000000042")


@pytest.fixture
def staged_bridge(tmp_path: Path) -> tuple[Path, Path]:
    """Model release layout so backend CI can render provider configs without building Rust."""
    release = tmp_path.resolve()
    binary = release / "rust-bin" / "meiva-mcp-bridge"
    binary.parent.mkdir()
    _ = binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(binary.stat().st_mode | S_IXUSR)
    return release / ".venv" / "bin" / "python", binary


def _scopes(
    python: Path, host_sock: Path, environ: dict[str, str]
) -> tuple[StdioMcpToolScope, ...]:
    servers = desktop_mcps.desktop_mcp_servers(
        python=python,
        agent_id=_AGENT,
        workspace=Path(environ["HOME"]) / "workspaces" / str(_AGENT),
        socket_path=host_sock,
        environ=environ,
        browser=True,
        computer=True,
    )
    return desktop_mcps.desktop_mcp_scopes(servers, environ=environ)


def _bind_unix_socket(path: Path) -> socket.socket:
    path.parent.mkdir(parents=True, exist_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen(1)
    return sock


def test_desktop_mcp_long_node_home_server_client_parity(
    tmp_path: Path, staged_bridge: tuple[Path, Path]
) -> None:
    python, _ = staged_bridge
    long_home = tmp_path / ("cutover-" + "z" * 85) / "node-home"
    run_dir = long_home / "run"
    run_dir.mkdir(parents=True)
    host_sock = run_dir / "host-sdk.sock"

    chrome_sock = chrome_mcp_socket(long_home, 9222)
    comp_sock = computer_mcp_socket(long_home)
    assert len(str(chrome_sock).encode("utf-8")) <= MCP_SUN_PATH_MAX
    assert len(str(comp_sock).encode("utf-8")) <= MCP_SUN_PATH_MAX

    _ = ensure_mcp_socket_parent(chrome_sock)
    _ = ensure_mcp_socket_parent(comp_sock)
    s_chrome = _bind_unix_socket(chrome_sock)
    s_comp = _bind_unix_socket(comp_sock)
    try:
        base_env = {
            "HOME": str(tmp_path),
            "OPENAI_API_KEY": "not forwarded",
            "HTTPS_PROXY": "http://proxy.example",
            "MEIVA_AGENT_ID": str(_AGENT),
            MEIVA_HOME_ENV: str(long_home),
            HOST_SDK_SOCKET_ENV: str(host_sock),
        }
        injected = desktop_mcps.desktop_mcp_environment(host_sock, base_env)
        assert injected[CHROME_MCP_SOCKET_ENV] == str(chrome_sock)
        assert injected[COMPUTER_MCP_SOCKET_ENV] == str(comp_sock)

        scopes = _scopes(python, host_sock, base_env)
        assert [scope.server.name for scope in scopes] == ["chrome", "computer_use"]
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
                str(_AGENT),
                "http://proxy.example",
                None,
            )

        assert mcps.direct_desktop_proxy("chrome", base_env) is not None
        assert mcps.direct_desktop_proxy("computer_use", base_env) is not None
    finally:
        s_chrome.close()
        s_comp.close()
        chrome_sock.unlink(missing_ok=True)
        comp_sock.unlink(missing_ok=True)


def test_desktop_mcp_scopes_carry_each_bridge_socket_and_never_meiva_host(
    staged_bridge: tuple[Path, Path],
) -> None:
    python, binary = staged_bridge
    with tempfile.TemporaryDirectory(prefix="mh-dm-", dir="/tmp") as td:
        run_dir = Path(td)
        host_sock = run_dir / "host-sdk.sock"
        chrome_sock = run_dir / "chrome-mcp.9222.sock"
        computer_sock = run_dir / "computer-mcp.sock"

        s_chrome = _bind_unix_socket(chrome_sock)
        s_comp = _bind_unix_socket(computer_sock)
        try:
            environ = {"HOME": td, HOST_SDK_SOCKET_ENV: str(host_sock), "HTTPS_PROXY": "p"}
            # Claude and Codex put these socket paths and Agent facts on a command line.
            servers = desktop_mcps.desktop_mcp_servers(
                python=python,
                agent_id=_AGENT,
                workspace=run_dir / "workspace",
                socket_path=host_sock,
                environ=environ,
                browser=True,
                computer=True,
            )
            assert dict(servers[0].env) == {
                "MEIVA_AGENT_ID": str(_AGENT),
                "MEIVA_WORKSPACE": str(run_dir / "workspace"),
                HOST_SDK_SOCKET_ENV: str(host_sock),
                CHROME_MCP_SOCKET_ENV: str(chrome_sock),
            }
            scopes = desktop_mcps.desktop_mcp_scopes(servers, environ=environ)
            names = [scope.server.name for scope in scopes]
            assert names == ["chrome", "computer_use"]
            assert [scope.name for scope in scopes] == ["mcp_chrome", "mcp_computer_use"]
            assert "meiva_host" not in names

            chrome_env = dict(scopes[0].server.env)
            comp_env = dict(scopes[1].server.env)
            assert chrome_env[CHROME_MCP_SOCKET_ENV] == str(chrome_sock)
            assert comp_env[COMPUTER_MCP_SOCKET_ENV] == str(computer_sock)
            assert [scope.server.command for scope in scopes] == [binary, binary]
            assert [scope.server.args for scope in scopes] == [
                ("--kind", "browser"),
                ("--kind", "computer"),
            ]
        finally:
            s_chrome.close()
            s_comp.close()


@pytest.mark.parametrize(
    ("browser", "computer", "expected"),
    [
        (False, False, {}),
        (True, False, {"chrome": "meiva_chrome"}),
        (False, True, {"computer_use": "meiva_computer"}),
        (True, True, {"chrome": "meiva_chrome", "computer_use": "meiva_computer"}),
    ],
)
def test_managed_desktop_servers_and_instructions(
    tmp_path: Path,
    staged_bridge: tuple[Path, Path],
    browser: bool,
    computer: bool,
    expected: dict[str, str],
) -> None:
    """Configured services are mounted even before the daemons open their sockets."""
    root = tmp_path.resolve()
    executable = Path(sys.executable)
    python, binary = staged_bridge
    if not expected:
        binary.unlink()

    def config(harness: Harness) -> HostHarnessConfig:
        return HostHarnessConfig(
            harness,
            root,
            {"HOME": str(root)},
            executable,
            root,
            tools=HostToolLaunch(root / "host-sdk.sock", python, _AGENT, lambda _: nullcontext()),
            meiva_home=root / "meiva-home",
            settings=prompt_settings(),
            shared_browser=browser,
            computer_service=computer,
        )

    claude = open_host_claude_session(
        config(Harness.CLAUDE_CODE), system_clock(), fresh=str(_AGENT)
    )
    codex = open_host_codex_session(config(Harness.CODEX), system_clock())
    argv = build_cli_args(claude.config, cli_path="claude")
    if expected:
        mcp_config = object_of(json.loads, argv[argv.index("--mcp-config") + 1])
        assert is_object_dict(mcp_config)
        claude_servers = mcp_config["mcpServers"]
        assert is_object_dict(claude_servers) and sorted(claude_servers) == sorted(expected)
    _assert_desktop_servers(claude.config.mcp_servers, codex.config.mcp_servers, binary, expected)
    _assert_desktop_instructions(
        browser,
        computer,
        codex.config.developer_instructions or "",
        claude.config.system_prompt_append or "",
        agy_sdk_note(config(Harness.ANTIGRAVITY)) or "",
    )


def _assert_desktop_servers(
    claude: tuple[StdioMcpServer, ...],
    codex: tuple[StdioMcpServer, ...],
    binary: Path,
    expected: dict[str, str],
) -> None:
    assert [server.name for server in claude] == list(expected)
    assert [server.name for server in codex] == list(expected.values())
    for server in (*claude, *codex):
        assert server.command == binary
        kind = "computer" if server.name in {"computer_use", "meiva_computer"} else "browser"
        assert server.args == ("--kind", kind)
    for server in codex:
        env = dict(server.env)
        assert env["MEIVA_AGENT_ID"] == str(_AGENT)
        key = COMPUTER_MCP_SOCKET_ENV if server.name == "meiva_computer" else CHROME_MCP_SOCKET_ENV
        assert key in env


def _assert_desktop_instructions(
    browser: bool, computer: bool, codex_text: str, claude_text: str, agy_text: str
) -> None:
    assert ("Do not use your built-in browser" in codex_text) == browser
    assert "fine for desktop apps" not in codex_text
    for text, name in (
        (codex_text, "meiva_computer"),
        (claude_text, "computer_use"),
        (agy_text, "computer_use"),
    ):
        assert ("Shared Chrome" in text) == browser
        assert (shared_computer_rule(name) in text) == computer
        assert ("release_control" in text) == computer
