"""Per-agent computer MCP bridge: stdio MCP server in front of the shared service.

Speaks the standard MCP protocol to one agent (over stdio) and forwards every
call over a Unix socket to the per-machine `services.desktop.computer.mcp_daemon`, which
executes desktop actions through the signed permissions helper and audits them.
The tool list passes through verbatim from the daemon (single source of truth).
`agent_id` is stamped on every request from this process's identity, so the
audit stream carries the acting agent.

Wired in meiva_builtins/mcps/computer_use/.mcp.json as the compatibility command for older daemons
(the MCP daemon's primary path dials the service directly — see
meiva/mcps/_computer.py). Takes no arguments (the socket path is derived from
settings, matching the daemon). The MCP daemon spawns it with cwd pinned to the
repo root (`meiva/mcps/config.py:server_cwd`), so the relative interpreter path
resolves there:

    .venv/bin/python -m services.desktop.computer.mcp_wrapper
"""

from __future__ import annotations

import argparse
import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from base.config.domains.sandbox import SandboxSettings
from base.host.boundary.json_values import is_object_list
from base.host.env.agent_env import (
    AGENT_ID_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    MEIVA_HOME_ENV,
    host_sdk_socket_from,
)
from base.host.env.boot_actions import boot_process_environment
from base.host.net.resilience import retry_asleep
from base.paths import computer_mcp_socket, meiva_home
from services.desktop.browser.routing.mcp_socket_bridge import (
    ReconnectingLink,
    SocketLink,
    dial_unix_socket,
)


def _agent_id() -> int | None:
    """This process's agent identity (None when running outside an agent)."""
    import os

    raw = os.environ.get(AGENT_ID_ENV)
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


class Link(SocketLink):
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        timeout_reader: Callable[[], float],
        agent_id: int | None,
    ) -> None:
        super().__init__(
            reader,
            writer,
            service_label="computer MCP daemon",
            timeout_reader=timeout_reader,
            extra_fields={"agent_id": agent_id},
        )


class ReconnectingSocketLink(ReconnectingLink):
    def __init__(
        self,
        *,
        sock: str,
        timeout_reader: Callable[[], float],
        agent_id: int | None,
        asleep: Callable[[float], Awaitable[None]] = retry_asleep,
    ) -> None:
        super().__init__(
            lambda: dial_unix_socket(sock, service_label="computer MCP daemon", asleep=asleep),
            lambda reader, writer: Link(
                reader, writer, timeout_reader=timeout_reader, agent_id=agent_id
            ),
            max_attempts=6,
            base_delay=0.5,
            close_on_error=lambda _exc: True,
            asleep=asleep,
        )


async def _serve(*, sock: str, timeout_reader: Callable[[], float]) -> None:
    link = ReconnectingSocketLink(sock=sock, timeout_reader=timeout_reader, agent_id=_agent_id())

    async def _list_tools(_ctx: object, _params: object) -> types.ListToolsResult:
        tools = await link.request({"method": "list_tools"})
        if not is_object_list(tools):
            raise TypeError(
                "the computer daemon answered list_tools with something other than a list"
            )
        return types.ListToolsResult(tools=[types.Tool.model_validate(t) for t in tools])

    async def _call_tool(_ctx: object, params: types.CallToolRequestParams) -> types.CallToolResult:
        result = await link.request(
            {"method": "call_tool", "tool": params.name, "args": params.arguments or {}}
        )
        return types.CallToolResult.model_validate(result)

    server: Server[object] = Server(
        "computer_use", on_list_tools=_list_tools, on_call_tool=_call_tool
    )

    async with stdio_server() as (server_read, server_write):
        await server.run(server_read, server_write, server.create_initialization_options())


@dataclass(frozen=True)
class ComputerWrapperArgs:
    socket: Path | None = None
    home: Path | None = None


def parse_args(argv: Sequence[str] | None = None) -> ComputerWrapperArgs:
    parser = argparse.ArgumentParser(description="Per-agent computer-use MCP stdio bridge")
    _ = parser.add_argument("--socket", type=Path, default=None)
    _ = parser.add_argument("--home", type=Path, default=None)
    ns = vars(parser.parse_args(argv))
    return ComputerWrapperArgs(
        socket=ns["socket"] if isinstance(ns["socket"], Path) else None,
        home=ns["home"] if isinstance(ns["home"], Path) else None,
    )


def direct_socket_path(
    args: ComputerWrapperArgs, environ: Mapping[str, str] | None = None
) -> Path | None:
    env = os.environ if environ is None else environ
    if args.socket is not None:
        return Path(args.socket).expanduser()
    if explicit := env.get(COMPUTER_MCP_SOCKET_ENV):
        return Path(explicit).expanduser()
    home: Path | None = Path(args.home).expanduser() if args.home is not None else None
    raw_host_sock = host_sdk_socket_from(env)
    if home is None and raw_host_sock and not env.get("MEIVA_DB_URL"):
        if raw_home := env.get(MEIVA_HOME_ENV):
            home = Path(raw_home).expanduser()
        else:
            owner_sock = Path(raw_host_sock).expanduser()
            home = (
                owner_sock.parent.parent if owner_sock.parent.name == "run" else owner_sock.parent
            )
    return None if home is None else computer_mcp_socket(home)


def _timeout_from_env() -> float:
    raw = os.environ.get("MEIVA_MCP_CONNECT_TIMEOUT_SECONDS")
    if raw:
        with suppress(ValueError):
            return float(raw)
    return 60.0


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    direct_sock = direct_socket_path(args)
    if direct_sock is not None:
        timeout_s = _timeout_from_env()
        asyncio.run(_serve(sock=str(direct_sock), timeout_reader=lambda: timeout_s))
        return
    home = meiva_home()
    timeout_s = SandboxSettings.from_environment(
        boot_process_environment(home)
    ).mcp_connect_timeout_seconds
    asyncio.run(_serve(sock=str(computer_mcp_socket(home)), timeout_reader=lambda: timeout_s))


if __name__ == "__main__":
    main()
