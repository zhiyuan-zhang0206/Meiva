import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import UUID

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, TextContent, Tool

from base.agents.incarnation.owner_sdk import OwnerSDKClient, OwnerSDKError, SendToAgent, SpawnAgent
from base.api_contracts.agent_contract import Harness
from base.host.boundary.json_values import is_object_dict
from base.host.env.agent_env import OWNER_SDK_SOCKET_ENV

from .owner_peer_mcp import PEER_TOOL_ARGUMENT, PEER_TOOL_SUMMARIES, call_peer_tool, peer_tool

OWNER_MCP_SERVER_NAME = "meiva_owner"
OWNER_MCP_MODULE = "services.agent_runner.agent_host.invocation.provider.owner_sdk_mcp"
OWNER_SPAWN_TOOL = "spawn_agent"
OWNER_SPAWN_ARGUMENT = "--allow-spawn"
_BIRTH_HARNESSES = (Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY)
OWNER_TOOL_SUMMARIES = (
    ("agent_identity", "Read agent identity"),
    ("send_message", "Send agent message"),
    (OWNER_SPAWN_TOOL, "Spawn managed agent"),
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


def parse_owner_spawn(arguments: object) -> SpawnAgent:
    allowed = {
        "operation_key",
        "prompt",
        "label",
        "display_to_user",
        "harness",
        "model",
        "reasoning_effort",
    }
    if (
        not is_object_dict(arguments)
        or not isinstance(arguments.get("operation_key"), str)
        or arguments.keys() - allowed
    ):
        raise ValueError("Managed birth requires its operation key and approved input fields")
    fields = dict(arguments)
    if "harness" in fields:
        raw = fields["harness"]
        if not isinstance(raw, str) or raw not in _BIRTH_HARNESSES:
            raise ValueError("Managed birth requires a supported external harness")
        fields["harness"] = Harness(raw)
    return SpawnAgent.model_validate(fields)


def _spawn(client: OwnerSDKClient, arguments: object) -> str:
    return json.dumps({"agent_id": client.spawn(parse_owner_spawn(arguments))})


def _spawn_tool() -> Tool:
    return Tool(
        name=OWNER_SPAWN_TOOL,
        description=_description(
            OWNER_SPAWN_TOOL,
            "Create a local child with an approved profile. Select an approved harness, model, or effort if needed. Reuse the operation key after an uncertain result.",
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["operation_key"],
            "properties": {
                "operation_key": {"type": "string"},
                "prompt": {"type": "string"},
                "label": {"type": "string"},
                "display_to_user": {"type": "boolean"},
                "harness": {"type": "string", "enum": [item.value for item in _BIRTH_HARNESSES]},
                "model": {"type": "string"},
                "reasoning_effort": {"type": "string"},
            },
        },
    )


async def serve_owner_sdk(
    client: OwnerSDKClient, *, allow_spawn: bool = False, peer_tools: tuple[str, ...] = ()
) -> None:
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
                *([_spawn_tool()] if allow_spawn else []),
                *(peer_tool(name) for name in peer_tools),
            ]
        )

    async def call(_context: object, params: CallToolRequestParams) -> CallToolResult:
        try:
            match params.name:
                case "agent_identity" if params.arguments in (None, {}):
                    content = (await asyncio.to_thread(client.identity)).model_dump_json()
                case "send_message":
                    content = await asyncio.to_thread(_send, client, params.arguments)
                case "spawn_agent" if allow_spawn:
                    content = await asyncio.to_thread(_spawn, client, params.arguments)
                case str() as name if name in peer_tools:
                    content = await asyncio.to_thread(
                        call_peer_tool, client, name, params.arguments
                    )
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
    options = sys.argv[1:]
    names = PEER_TOOL_SUMMARIES.keys()
    permitted = {OWNER_SPAWN_ARGUMENT, *(PEER_TOOL_ARGUMENT + name for name in names)}
    if len(set(options)) != len(options) or set(options) - permitted:
        raise ValueError("Invalid Owner SDK tools launch options")
    asyncio.run(
        serve_owner_sdk(
            OwnerSDKClient(Path(os.environ[OWNER_SDK_SOCKET_ENV])),
            allow_spawn=OWNER_SPAWN_ARGUMENT in options,
            peer_tools=tuple(name for name in names if PEER_TOOL_ARGUMENT + name in options),
        )
    )
