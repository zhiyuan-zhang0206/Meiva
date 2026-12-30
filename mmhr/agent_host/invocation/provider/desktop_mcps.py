from __future__ import annotations

import stat
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from base.host.env.agent_env import (
    AGENT_ID_ENV,
    CHROME_MCP_SOCKET_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
    MEIVA_HOME_ENV,
    MEIVA_WORKSPACE_ENV,
    host_sdk_socket_from,
)
from base.host.env.port_table import FIXED_PORTS
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.lm.harness.session.acp.transport import StdioMcpToolScope
from base.lm.harness.session.mcp_server import StdioMcpServer
from base.paths import (
    chrome_mcp_socket,
    chrome_mcp_socket_candidates,
    computer_mcp_socket,
)
from mmhr.desktop.rust_bridge_bin import BridgeKind, resolve_mcp_bridge_command


def resolve_run_dir(socket_path: Path | None, environ: Mapping[str, str]) -> Path | None:
    if socket_path is not None:
        return socket_path.parent
    raw_home = environ.get(MEIVA_HOME_ENV)
    if raw_home:
        return Path(raw_home).expanduser() / "run"
    return None


def _resolve_node_home(run_dir: Path | None, environ: Mapping[str, str]) -> Path | None:
    if raw_home := environ.get(MEIVA_HOME_ENV):
        return Path(raw_home).expanduser()
    if run_dir is None:
        return None
    if run_dir.name == "run":
        return run_dir.parent
    return None


def _resolve_chrome_socket(run_dir: Path | None, environ: Mapping[str, str]) -> Path | None:
    if explicit := environ.get(CHROME_MCP_SOCKET_ENV):
        return Path(explicit).expanduser()
    port = FIXED_PORTS["browser"]
    if (home := _resolve_node_home(run_dir, environ)) is not None:
        active = [p for p in chrome_mcp_socket_candidates(home) if is_active_socket(p)]
        if active:
            return active[0]
        return chrome_mcp_socket(home, port)
    if run_dir is None:
        return None
    if run_dir.is_dir():
        active = [p for p in sorted(run_dir.glob("chrome-mcp.*.sock")) if is_active_socket(p)]
        if active:
            return active[0]
    return run_dir / f"chrome-mcp.{port}.sock"


def _resolve_computer_socket(run_dir: Path | None, environ: Mapping[str, str]) -> Path | None:
    if explicit := environ.get(COMPUTER_MCP_SOCKET_ENV):
        return Path(explicit).expanduser()
    if (home := _resolve_node_home(run_dir, environ)) is not None:
        return computer_mcp_socket(home)
    if run_dir is None:
        return None
    return run_dir / "computer-mcp.sock"


def is_active_socket(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        return stat.S_ISSOCK(path.stat().st_mode)
    except OSError:
        return False


def desktop_mcp_environment(socket_path: Path | None, environ: Mapping[str, str]) -> dict[str, str]:
    run_dir = resolve_run_dir(socket_path, environ)
    chrome_sock = _resolve_chrome_socket(run_dir, environ)
    computer_sock = _resolve_computer_socket(run_dir, environ)
    env: dict[str, str] = {}
    if chrome_sock is not None:
        env[CHROME_MCP_SOCKET_ENV] = str(chrome_sock)
    if computer_sock is not None:
        env[COMPUTER_MCP_SOCKET_ENV] = str(computer_sock)
    return env


def desktop_mcp_servers(
    *,
    python: Path | None,
    agent_id: UUID,
    workspace: Path,
    socket_path: Path | None,
    environ: Mapping[str, str],
    browser: bool,
    computer: bool,
) -> tuple[StdioMcpServer, ...]:
    """The desktop tools a harness CLI mounts: the one list every provider format starts from.

    `browser` and `computer` say which services this node runs, not which are up: a session that
    opens before its service still mounts the bridge, which connects when a tool is used.
    A configured service with a socket path requires an installed bridge executable.
    `env` holds only socket paths and Agent facts, so a provider may put it on a command line.
    """
    if python is None or not python.is_absolute():
        return ()
    run_dir = resolve_run_dir(socket_path, environ)
    shared_facts = {AGENT_ID_ENV: str(agent_id), MEIVA_WORKSPACE_ENV: str(workspace)}
    if host_sock := host_sdk_socket_from(environ):
        shared_facts[HOST_SDK_SOCKET_ENV] = host_sock
    candidates: tuple[tuple[bool, str, BridgeKind, str, Path | None], ...] = (
        (
            browser,
            "chrome",
            "browser",
            CHROME_MCP_SOCKET_ENV,
            _resolve_chrome_socket(run_dir, environ),
        ),
        (
            computer,
            # Claude Code reserves `computer-use` for its own server and drops ours without an error.
            "computer_use",
            "computer",
            COMPUTER_MCP_SOCKET_ENV,
            _resolve_computer_socket(run_dir, environ),
        ),
    )
    servers: list[StdioMcpServer] = []
    for configured, name, kind, socket_env, sock in candidates:
        if not (configured and sock is not None):
            continue
        command, args = resolve_mcp_bridge_command(kind, python=python, environ=environ)
        servers.append(
            StdioMcpServer(
                name=name,
                command=command,
                args=args,
                env=tuple({**shared_facts, socket_env: str(sock)}.items()),
            )
        )
    return tuple(servers)


def desktop_mcp_scopes(
    servers: tuple[StdioMcpServer, ...], *, environ: Mapping[str, str]
) -> tuple[StdioMcpToolScope, ...]:
    """The Antigravity form: ACP takes each server with its whole closed environment."""
    homes = ProcessHomes.from_environment(environ, user_home=Path(environ["HOME"]))
    return tuple(
        StdioMcpToolScope(
            server=replace(
                server,
                env=tuple(
                    process_environment(
                        ProcessKind.MCP_WRAPPER,
                        environ=environ,
                        homes=homes,
                        launch_facts=dict(server.env),
                    ).items()
                ),
            ),
            name=f"mcp_{server.name}",
            permission_input=(),
            authorize=lambda _pid, _session: False,
        )
        for server in servers
    )
