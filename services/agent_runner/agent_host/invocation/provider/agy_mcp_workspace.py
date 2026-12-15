from __future__ import annotations

import asyncio
import os
import stat
import sys
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, TextContent, Tool

from base.agents.incarnation.host_sdk import HostSDKClient, HostSDKError
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV, host_sdk_socket_from
from base.lm.harness.session.acp.transport import StdioMcpServer, StdioMcpToolScope

_SERVER = "meiva_workspace"
_ROOT = "antigravity.google/root_conversation_id"
_LIMIT = 4096


@dataclass(frozen=True, slots=True)
class PinnedWorkspaceRead:
    path: Path
    digest: bytes

    def __post_init__(self) -> None:
        if self.path.is_absolute() or not self.path.parts or ".." in self.path.parts:
            raise ValueError("A workspace read requires a file path relative to the workspace")
        if len(self.digest) != sha256().digest_size:
            raise ValueError("A workspace read requires a SHA-256 digest")


def _tool(name: str) -> str:
    return f"read_{name}"


def _label(name: str) -> str:
    return f"Read workspace {name}"


def workspace_read_scopes(
    python: Path, socket: Path, names: Iterable[str], authorize: Callable[[str, int, str], bool]
) -> tuple[StdioMcpToolScope, ...]:
    registered = tuple(names)
    if not registered:
        return ()
    server = StdioMcpServer(
        name=_SERVER,
        command=python,
        args=(
            "-I",
            "-m",
            "services.agent_runner.agent_host.invocation.provider.agy_mcp_workspace",
            *registered,
        ),
        env=((HOST_SDK_SOCKET_ENV, str(socket)),),
    )
    return tuple(
        StdioMcpToolScope(
            server,
            f"mcp_{_SERVER}_{_tool(name)}",
            (("toolSummary", _label(name)),),
            partial(authorize, name),
        )
        for name in registered
    )


def read_pinned_workspace_file(workspace: Path, scope: PinnedWorkspaceRead) -> str:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as directories:
        parent = os.open(workspace, flags)
        _ = directories.callback(os.close, parent)
        for part in scope.path.parts[:-1]:
            parent = os.open(part, flags, dir_fd=parent)
            _ = directories.callback(os.close, parent)
        fd = os.open(scope.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("The workspace read requires a regular file")
            body = stream.read(_LIMIT + 1)
    if len(body) > _LIMIT or sha256(body).digest() != scope.digest:
        raise ValueError("The workspace read does not match its configured digest")
    return body.decode("utf-8")


def _session(params: CallToolRequestParams) -> UUID:
    if params.arguments != {}:
        raise ValueError("The workspace read accepts only an empty argument object")
    root = None if params.meta is None else params.meta.get(_ROOT)
    if not isinstance(root, str):
        raise TypeError("The workspace read requires the ACP root session")
    return UUID(root)


async def serve_workspace_reads(client: HostSDKClient, names: tuple[str, ...]) -> None:
    by_tool = {_tool(name): name for name in names}

    async def list_tools(_context: object, _params: object) -> ListToolsResult:
        return ListToolsResult(
            tools=[
                Tool(
                    name=tool,
                    description=f"Read the configured workspace file once. Use {_label(name)!r} as the tool summary.",
                    input_schema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                )
                for tool, name in by_tool.items()
            ]
        )

    async def call(_context: object, params: CallToolRequestParams) -> CallToolResult:
        try:
            content = await asyncio.to_thread(
                client.read_workspace, by_tool[params.name], _session(params)
            )
        except (HostSDKError, KeyError, TypeError, ValueError):
            return CallToolResult(
                content=[TextContent(type="text", text="The workspace read was denied")],
                is_error=True,
            )
        return CallToolResult(content=[TextContent(type="text", text=content)])

    server: Server[None] = Server("owner-workspace", on_list_tools=list_tools, on_call_tool=call)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    sock = host_sdk_socket_from(os.environ)
    if not sock:
        raise HostSDKError("missing host SDK socket")
    asyncio.run(serve_workspace_reads(HostSDKClient(Path(sock)), tuple(sys.argv[1:])))
