import asyncio
import os
from pathlib import Path
from uuid import UUID

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, TextContent, Tool

from base.agents.incarnation.owner_sdk import OwnerSDKClient, OwnerSDKError, SendToAgent
from base.host.boundary.json_values import is_object_dict
from base.host.env.agent_env import OWNER_SDK_SOCKET_ENV

OWNER_MCP_SERVER_NAME = "meiva_owner"
OWNER_MCP_MODULE = "services.agent_runner.agent_host.invocation.provider.owner_sdk_mcp"
OWNER_TOOL_SUMMARIES = (
    ("agent_identity", "Read agent identity"),
    ("send_message", "Send agent message"),
)


def _description(operation: str, purpose: str) -> str:
    return f"{purpose} Use {dict(OWNER_TOOL_SUMMARIES)[operation]!r} as the tool summary."


def parse_owner_send(arguments: object) -> SendToAgent:
    if not is_object_dict(arguments) or set(arguments) != {"target", "content", "operation_key"}:
        raise ValueError("The send requires a target, content, and operation key")
    fields = dict(arguments)
    target = fields["target"]
    if isinstance(target, str):
        identifier = UUID(target)
        if str(identifier) != target:
            raise ValueError("The Agent target UUID must be canonical")
        fields["target"] = identifier
    return SendToAgent.model_validate(fields)


def _send(client: OwnerSDKClient, arguments: object) -> str:
    request = parse_owner_send(arguments)
    client.send(request.target, request.content, operation_key=request.operation_key)
    return "accepted"


async def serve_owner_sdk(client: OwnerSDKClient) -> None:
    async def list_tools(_context: object, _params: object) -> ListToolsResult:
        return ListToolsResult(
            tools=[
                Tool(
                    name="agent_identity",
                    description=_description(
                        "agent_identity", "Read this Agent's current verified identity."
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                ),
                Tool(
                    name="send_message",
                    description=_description(
                        "send_message", "Send approved chat using a stable operation key."
                    ),
                    input_schema={
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["target", "content", "operation_key"],
                        "properties": {
                            "target": {"type": ["string", "integer"]},
                            "content": {"type": "string"},
                            "operation_key": {"type": "string"},
                        },
                    },
                ),
            ]
        )

    async def call(_context: object, params: CallToolRequestParams) -> CallToolResult:
        try:
            match params.name:
                case "agent_identity" if params.arguments in (None, {}):
                    content = (await asyncio.to_thread(client.identity)).model_dump_json()
                case "send_message":
                    content = await asyncio.to_thread(_send, client, params.arguments)
                case _:
                    return _denied()
        except (OwnerSDKError, ValueError):
            return _denied()
        return CallToolResult(content=[TextContent(type="text", text=content)])

    server: Server[None] = Server("meiva-owner", on_list_tools=list_tools, on_call_tool=call)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def _denied() -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text="The current Owner denied the SDK request")],
        is_error=True,
    )


if __name__ == "__main__":
    asyncio.run(serve_owner_sdk(OwnerSDKClient(Path(os.environ[OWNER_SDK_SOCKET_ENV]))))
