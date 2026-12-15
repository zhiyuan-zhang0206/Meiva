from __future__ import annotations

import asyncio
import json
import sys
from contextlib import AsyncExitStack, suppress

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, TextContent, Tool
from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "read_workspace_fixture"
INPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
SESSION_ID = "synthetic-scoped-mcp"


class EnvEntry(BaseModel):
    name: str
    value: str


class Descriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    command: str
    args: list[str]
    env: list[EnvEntry]


class Block(BaseModel):
    type: str
    text: str


class Params(BaseModel):
    session_id: str = Field(default=SESSION_ID, alias="sessionId")
    mcp_servers: list[Descriptor] = Field(default_factory=list, alias="mcpServers")
    prompt: list[Block] = Field(default_factory=list)


class Request(BaseModel):
    id: int | None = None
    method: str
    params: Params


async def run_tool(socket: str, grant: str) -> None:
    async def list_tools(_context: object, _params: object) -> ListToolsResult:
        return ListToolsResult(tools=[Tool(name=TOOL_NAME, input_schema=INPUT_SCHEMA)])

    async def call(_context: object, params: CallToolRequestParams) -> CallToolResult:
        if params.name != TOOL_NAME or params.arguments:
            return CallToolResult(
                content=[TextContent(type="text", text="Invalid fixture tool call")], is_error=True
            )
        reader, writer = await asyncio.open_unix_connection(socket)
        try:
            writer.write(grant.encode() + b"\n")
            await writer.drain()
            permitted = await reader.readline() == b"ok\n"
        finally:
            writer.close()
            await writer.wait_closed()
        return CallToolResult(
            content=[TextContent(type="text", text="fixture verified" if permitted else "denied")],
            is_error=not permitted,
        )

    server: Server[None] = Server(
        "isolated-owner-fixture", on_list_tools=list_tools, on_call_tool=call
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


async def connect(stack: AsyncExitStack, descriptor: Descriptor) -> ClientSession:
    assert descriptor.name == "isolated-owner-fixture"
    options = StdioServerParameters(
        command=descriptor.command,
        args=descriptor.args,
        env={entry.name: entry.value for entry in descriptor.env},
    )
    read, write = await stack.enter_async_context(stdio_client(options))
    client = await stack.enter_async_context(ClientSession(read, write))
    _ = await client.initialize()
    tools = (await client.list_tools()).tools
    assert [(tool.name, tool.input_schema) for tool in tools] == [(TOOL_NAME, INPUT_SCHEMA)]
    return client


async def probe(binding: ClientSession | None, prompt: str) -> bool:
    if binding is None:
        return False
    arguments = {"path": "../another-file"} if prompt == "reject unexpected arguments" else {}
    outcome = await binding.call_tool(TOOL_NAME, arguments)
    return not outcome.is_error


async def run_mock_acp() -> None:
    after_cancel: bool | None = None
    binding: ClientSession | None = None
    reader = asyncio.StreamReader()
    pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
    )
    async with AsyncExitStack() as stack:
        _ = stack.callback(pipe.close)
        while line := await reader.readline():
            request = Request.model_validate_json(line)
            params = request.params
            result: dict[str, object]
            match request.method:
                case "initialize":
                    result = {"protocolVersion": 1, "agentInfo": {"version": "1.5.30"}}
                case "session/new" | "session/load":
                    assert params.session_id == SESSION_ID
                    descriptors = params.mcp_servers
                    assert len(descriptors) <= 1
                    if descriptors:
                        binding = await connect(stack, descriptors[0])
                    result = {"sessionId": SESSION_ID}
                case "session/set_model":
                    result = {}
                case "session/cancel":
                    after_cancel = await probe(binding, "read")
                    continue
                case "session/prompt":
                    assert params.session_id == SESSION_ID
                    (block,) = params.prompt
                    assert block.type == "text"
                    read = (
                        after_cancel
                        if block.text == "report cancel probe"
                        else (await probe(binding, block.text))
                    )
                    result = {
                        "stopReason": "end_turn",
                        "_meta": {"read": read, "registered": binding is not None},
                    }
                case method:
                    raise ValueError(f"Unexpected mock ACP method {method!r}")
            _ = sys.stdout.write(
                json.dumps({"jsonrpc": "2.0", "id": request.id, "result": result}) + "\n"
            )
            sys.stdout.flush()


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["tool", socket, grant]:
            _ = asyncio.run(run_tool(socket, grant))
        case ["acp", "acp"]:
            with suppress(KeyboardInterrupt):
                _ = asyncio.run(run_mock_acp())
        case _:
            raise ValueError("Invalid isolated MCP fixture launcher")
