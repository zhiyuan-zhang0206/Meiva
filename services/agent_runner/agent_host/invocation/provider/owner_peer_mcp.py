import json

from mcp.types import Tool

from base.agents.incarnation.owner_sdk import (
    InterruptAgent,
    OwnerSDKClient,
    ReadAgentDirectory,
    ReadAgentLastMessage,
    ReadAgentStatus,
)
from base.host.boundary.json_values import is_object_dict

PEER_TOOL_ARGUMENT = "--peer-tool="
PEER_TOOL_SUMMARIES = {
    "list_agents": "List Agents",
    "get_status": "Read Agent status",
    "get_last_message": "Read Agent last message",
    "interrupt": "Interrupt Agent with reason",
}
_SCHEMAS = {
    "list_agents": ReadAgentDirectory,
    "get_status": ReadAgentStatus,
    "get_last_message": ReadAgentLastMessage,
    "interrupt": InterruptAgent,
}


def peer_tool_arguments(names: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(f"{PEER_TOOL_ARGUMENT}{name}" for name in names)


def valid_peer_tool(name: str, arguments: dict[str, object]) -> bool:
    try:
        _ = _request(name, arguments)
    except ValueError:
        return False
    return True


def _request(
    name: str, arguments: object
) -> ReadAgentDirectory | ReadAgentStatus | ReadAgentLastMessage | InterruptAgent:
    if not is_object_dict(arguments) or "action" in arguments:
        raise ValueError("Agent tool requires its own arguments")
    request = _SCHEMAS[name].model_validate(arguments)
    if isinstance(request, InterruptAgent) and request.operation_key is None:
        raise ValueError("Agent interruption requires a stable operation key")
    return request


def peer_tool(name: str) -> Tool:
    schema = _SCHEMAS[name].model_json_schema()
    del schema["properties"]["action"]
    if name == "interrupt":
        schema["required"] = ["target", "message", "operation_key"]
    return Tool(name=name, description=PEER_TOOL_SUMMARIES[name], input_schema=schema)


def call_peer_tool(client: OwnerSDKClient, name: str, arguments: object) -> str:
    request = _request(name, {} if arguments is None else arguments)
    match request:
        case ReadAgentDirectory():
            return client.read_agents(request).model_dump_json()
        case ReadAgentStatus():
            result = client.agent_status(request.target)
        case ReadAgentLastMessage():
            result = client.agent_last_message(request.target)
        case InterruptAgent():
            result = client.interrupt(
                request.target, request.message, operation_key=request.operation_key
            )
    return json.dumps(result)
