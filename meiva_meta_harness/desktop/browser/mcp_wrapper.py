"""Per-agent chrome MCP bridge: stdio MCP server in front of the shared service.

Speaks the standard MCP protocol to one agent (over stdio) and forwards every
call over a Unix socket to the per-machine `meiva_meta_harness.desktop.browser.mcp_daemon`, which
owns the single `chrome-devtools-mcp` upstream attached to the shared headed
Chrome. This process is thin and per-agent;
the heavy upstream + the page-affinity / cold-start logic live in the daemon, so
one Chrome client is shared instead of one per agent.

Wired in meiva_builtins/mcps/chrome/.mcp.json; takes no arguments (the socket path is derived
from its launch environment and the fixed CDP port, matching the daemon). The MCP daemon spawns it with cwd pinned to
the repo root (`meiva/mcps/config.py:server_cwd`), so the relative interpreter path
resolves there — launched directly rather than through `uv run`, which would hang
one resident wrapper process per agent:

    .venv/bin/python -m meiva_meta_harness.desktop.browser.mcp_wrapper
"""

from __future__ import annotations

import argparse
import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from base.api_contracts.identity import parse_agent_uuid
from base.host.boundary.json_values import is_object_list
from base.host.env.agent_env import (
    AGENT_ID_ENV,
    CHROME_MCP_SOCKET_ENV,
    MEIVA_HOME_ENV,
    host_sdk_socket_from,
)
from base.host.env.port_table import FIXED_PORTS
from base.host.net.resilience import retry_asleep
from base.paths import chrome_mcp_socket, chrome_mcp_socket_candidates, meiva_home
from meiva_meta_harness.desktop.mcp_socket_bridge import (
    CONNECT_TIMEOUT_S,
    ReconnectingLink,
    SocketLink,
    dial_unix_socket,
    is_transport_error,
)

# meiva:note
# The daemon explicitly rejected the request before forwarding it upstream.
_UPSTREAM_DOWN_MSG = "chrome upstream session is down; restart browser-mcp before continuing"


class Link(SocketLink):
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        timeout_reader: Callable[[], float],
        agent_id: UUID | None = None,
    ) -> None:
        super().__init__(
            reader,
            writer,
            service_label="chrome MCP daemon",
            timeout_reader=timeout_reader,
            extra_fields={} if agent_id is None else {"agent_id": str(agent_id)},
        )


# meiva:note
# The connect retry and the reconnect loop both wait through the callable the caller names, so one
# value drives every wait this wrapper makes.
def _connector(
    socket_path: Path,
    *,
    asleep: Callable[[float], Awaitable[None]] = retry_asleep,
) -> Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]:
    async def connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await dial_unix_socket(
            str(socket_path), service_label="chrome MCP daemon", asleep=asleep
        )

    return connect


class ReconnectingSocketLink(ReconnectingLink):
    def __init__(
        self,
        *,
        socket_path: Path,
        timeout_reader: Callable[[], float],
        agent_id: UUID | None = None,
        max_retries: int = 5,
        base_delay: float = 1.0,
        asleep: Callable[[float], Awaitable[None]] = retry_asleep,
    ) -> None:
        super().__init__(
            _connector(socket_path, asleep=asleep),
            lambda reader, writer: Link(
                reader, writer, timeout_reader=timeout_reader, agent_id=agent_id
            ),
            max_attempts=max_retries + 1,
            base_delay=base_delay,
            rejection_message=_UPSTREAM_DOWN_MSG,
            close_on_error=is_transport_error,
            asleep=asleep,
        )


async def _serve(
    *, socket_path: Path, timeout_reader: Callable[[], float], agent_id: UUID | None
) -> None:
    link = ReconnectingSocketLink(
        socket_path=socket_path, timeout_reader=timeout_reader, agent_id=agent_id
    )

    async def _list_tools(
        _ctx: object, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        tools = await link.request({"method": "list_tools"})
        if not is_object_list(tools):
            raise TypeError(
                "the chrome daemon answered list_tools with something other than a list"
            )
        return types.ListToolsResult(tools=[types.Tool.model_validate(t) for t in tools])

    async def _call_tool(_ctx: object, params: types.CallToolRequestParams) -> types.CallToolResult:
        result = await link.request(
            {"method": "call_tool", "tool": params.name, "args": params.arguments or {}}
        )
        return types.CallToolResult.model_validate(result)

    server: Server[object] = Server("chrome", on_list_tools=_list_tools, on_call_tool=_call_tool)
    try:
        async with stdio_server() as (server_read, server_write):
            await server.run(server_read, server_write, server.create_initialization_options())
    finally:
        link.close()


@dataclass(frozen=True)
class BrowserWrapperArgs:
    socket: Path | None = None
    home: Path | None = None


def parse_args(argv: Sequence[str] | None = None) -> BrowserWrapperArgs:
    parser = argparse.ArgumentParser(description="Per-agent Chrome MCP stdio bridge")
    _ = parser.add_argument("--socket", type=Path, default=None)
    _ = parser.add_argument("--home", type=Path, default=None)
    ns = vars(parser.parse_args(argv))
    return BrowserWrapperArgs(
        socket=ns["socket"] if isinstance(ns["socket"], Path) else None,
        home=ns["home"] if isinstance(ns["home"], Path) else None,
    )


def direct_socket_path(
    args: BrowserWrapperArgs, environ: Mapping[str, str] | None = None
) -> Path | None:
    env = os.environ if environ is None else environ
    if args.socket is not None:
        return Path(args.socket).expanduser()
    if explicit := env.get(CHROME_MCP_SOCKET_ENV):
        return Path(explicit).expanduser()
    home: Path | None = Path(args.home).expanduser() if args.home is not None else None
    raw_host_sock = host_sdk_socket_from(env)
    if home is None and raw_host_sock:
        if raw_home := env.get(MEIVA_HOME_ENV):
            home = Path(raw_home).expanduser()
        else:
            owner_sock = Path(raw_host_sock).expanduser()
            home = (
                owner_sock.parent.parent if owner_sock.parent.name == "run" else owner_sock.parent
            )
    if home is None:
        return None
    matches = chrome_mcp_socket_candidates(home)
    if matches:
        return matches[0]
    return chrome_mcp_socket(home, FIXED_PORTS["browser"])


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    direct_sock = direct_socket_path(args)
    sock = (
        direct_sock
        if direct_sock is not None
        else chrome_mcp_socket(meiva_home(), FIXED_PORTS["browser"])
    )
    # With an Agent id the daemon files this Agent's pages in its tab group and gives them a TTL.
    raw_agent = os.environ.get(AGENT_ID_ENV)
    agent_id = parse_agent_uuid(raw_agent) if raw_agent else None
    asyncio.run(
        _serve(socket_path=sock, timeout_reader=lambda: CONNECT_TIMEOUT_S, agent_id=agent_id)
    )


if __name__ == "__main__":
    main()
