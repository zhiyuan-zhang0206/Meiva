from __future__ import annotations

import stat
from collections.abc import Mapping
from pathlib import Path

from base.host.env.agent_env import (
    AGENT_ID_ENV,
    CHROME_MCP_SOCKET_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
    MEIVA_HOME_ENV,
    host_sdk_socket_from,
)
from base.host.env.port_table import FIXED_PORTS
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.paths import (
    chrome_mcp_socket,
    chrome_mcp_socket_candidates,
    computer_mcp_socket,
)
from meiva_meta_harness.harness.session.acp.transport import StdioMcpServer, StdioMcpToolScope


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


def _bridge_scope(
    *,
    name: str,
    module: str,
    python: Path,
    environ: Mapping[str, str],
    facts: Mapping[str, str],
) -> StdioMcpToolScope:
    env = process_environment(
        ProcessKind.MCP_WRAPPER,
        environ=environ,
        homes=ProcessHomes.from_environment(environ, user_home=Path(environ["HOME"])),
        launch_facts=facts,
    )
    server = StdioMcpServer(
        name=name,
        command=python,
        args=("-m", module),
        env=tuple(env.items()),
    )
    return StdioMcpToolScope(
        server=server,
        name=f"mcp_{name.replace('-', '_')}",
        permission_input=(),
        authorize=lambda _pid, _session: False,
    )


def desktop_mcp_scopes(
    *,
    python: Path | None,
    socket_path: Path | None,
    environ: Mapping[str, str],
) -> tuple[StdioMcpToolScope, ...]:
    if python is None or not python.is_absolute():
        return ()
    run_dir = resolve_run_dir(socket_path, environ)
    chrome_sock = _resolve_chrome_socket(run_dir, environ)
    computer_sock = _resolve_computer_socket(run_dir, environ)
    shared_facts: dict[str, str] = {}
    if host_sock := host_sdk_socket_from(environ):
        shared_facts[HOST_SDK_SOCKET_ENV] = host_sock
    if agent_id := environ.get(AGENT_ID_ENV):
        shared_facts[AGENT_ID_ENV] = agent_id
    scopes: list[StdioMcpToolScope] = []
    if is_active_socket(chrome_sock) and chrome_sock is not None:
        scopes.append(
            _bridge_scope(
                name="chrome",
                module="meiva_meta_harness.desktop.browser.mcp_wrapper",
                python=python,
                environ=environ,
                facts={**shared_facts, CHROME_MCP_SOCKET_ENV: str(chrome_sock)},
            )
        )
    if is_active_socket(computer_sock) and computer_sock is not None:
        scopes.append(
            _bridge_scope(
                name="computer-use",
                module="meiva_meta_harness.desktop.computer.mcp_wrapper",
                python=python,
                environ=environ,
                facts={**shared_facts, COMPUTER_MCP_SOCKET_ENV: str(computer_sock)},
            )
        )
    return tuple(scopes)
