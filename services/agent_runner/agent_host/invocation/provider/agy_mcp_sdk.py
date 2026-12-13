from collections.abc import Callable
from pathlib import Path

from base.host.env.agent_env import OWNER_SDK_SOCKET_ENV
from base.lm.harness.session.acp.transport import StdioMcpServer, StdioMcpToolScope

from .owner_sdk_mcp import (
    OWNER_MCP_MODULE,
    OWNER_MCP_SERVER_NAME,
    OWNER_TOOL_SUMMARIES,
    parse_owner_send,
)


def owner_action_scopes(
    python: Path,
    socket: Path,
    authorize: Callable[[int, str], bool],
    *,
    allow_send: bool,
) -> tuple[StdioMcpToolScope, ...]:
    server = StdioMcpServer(
        name=OWNER_MCP_SERVER_NAME,
        command=python,
        args=("-I", "-m", OWNER_MCP_MODULE),
        env=((OWNER_SDK_SOCKET_ENV, str(socket)),),
    )
    return tuple(
        StdioMcpToolScope(
            server,
            f"mcp_{server.name}_{tool}",
            (("toolSummary", summary),),
            authorize,
            _valid_send if tool == "send_message" else None,
        )
        for tool, summary in OWNER_TOOL_SUMMARIES
        if tool == "agent_identity" or (allow_send and tool == "send_message")
    )


def _valid_send(arguments: dict[str, object]) -> bool:
    try:
        _ = parse_owner_send(arguments)
    except ValueError:
        return False
    return True
