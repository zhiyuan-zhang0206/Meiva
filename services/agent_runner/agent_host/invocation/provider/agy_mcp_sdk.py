from collections.abc import Callable
from functools import partial
from pathlib import Path

from base.agents.incarnation.owner_sdk import SpawnAgent
from base.host.env.agent_env import OWNER_SDK_SOCKET_ENV
from base.lm.harness.session.acp.transport import StdioMcpServer, StdioMcpToolScope

from .owner_peer_mcp import PEER_TOOL_SUMMARIES, peer_tool_arguments, valid_peer_tool
from .owner_sdk_mcp import (
    OWNER_ASK_TOOL,
    OWNER_CLOSE_QUESTION_TOOL,
    OWNER_MCP_MODULE,
    OWNER_MCP_SERVER_NAME,
    OWNER_SPAWN_ARGUMENT,
    OWNER_SPAWN_TOOL,
    OWNER_TOOL_SUMMARIES,
    parse_owner_ask,
    parse_owner_question_close,
    parse_owner_send,
    parse_owner_spawn,
)


def owner_action_scopes(
    python: Path,
    socket: Path,
    authorize: Callable[[int, str], bool],
    *,
    allow_send: bool,
    allow_identity: bool = True,
    peer_tools: tuple[str, ...] = (),
    allow_ask: bool = False,
    allow_close_question: bool = False,
    spawn_authority: tuple[Callable[[int, str], bool], Callable[[SpawnAgent], bool]] | None = None,
) -> tuple[StdioMcpToolScope, ...]:
    server = StdioMcpServer(
        name=OWNER_MCP_SERVER_NAME,
        command=python,
        args=(
            "-I",
            "-m",
            OWNER_MCP_MODULE,
            *((OWNER_SPAWN_ARGUMENT,) if spawn_authority else ()),
            *peer_tool_arguments(peer_tools),
        ),
        env=((OWNER_SDK_SOCKET_ENV, str(socket)),),
    )
    summaries = dict(OWNER_TOOL_SUMMARIES)
    operations: list[StdioMcpToolScope] = []
    if allow_identity:
        operations.append(
            StdioMcpToolScope(
                server,
                f"mcp_{server.name}_agent_identity",
                (("toolSummary", summaries["agent_identity"]),),
                authorize,
            )
        )
    if allow_send:
        operations.append(
            StdioMcpToolScope(
                server,
                f"mcp_{server.name}_send_message",
                (("toolSummary", summaries["send_message"]),),
                authorize,
                _valid_send,
            )
        )
    for tool, allowed, parser in (
        (OWNER_ASK_TOOL, allow_ask, parse_owner_ask),
        (OWNER_CLOSE_QUESTION_TOOL, allow_close_question, parse_owner_question_close),
    ):
        if allowed:
            operations.append(
                StdioMcpToolScope(
                    server,
                    f"mcp_{server.name}_{tool}",
                    (("toolSummary", summaries[tool]),),
                    authorize,
                    partial(_valid_question, parser),
                )
            )
    if spawn_authority is not None:
        authorize_spawn, permits_spawn = spawn_authority
        operations.append(
            StdioMcpToolScope(
                server,
                f"mcp_{server.name}_{OWNER_SPAWN_TOOL}",
                (("toolSummary", summaries[OWNER_SPAWN_TOOL]),),
                authorize_spawn,
                partial(_valid_spawn, permits_spawn),
            )
        )
    operations.extend(
        StdioMcpToolScope(
            server,
            f"mcp_{server.name}_{name}",
            (("toolSummary", PEER_TOOL_SUMMARIES[name]),),
            authorize,
            partial(valid_peer_tool, name),
        )
        for name in peer_tools
    )
    return tuple(operations)


def _valid_question(parse: Callable[[object], object], arguments: dict[str, object]) -> bool:
    try:
        _ = parse(arguments)
    except (TypeError, ValueError):
        return False
    return True


def _valid_send(arguments: dict[str, object]) -> bool:
    try:
        _ = parse_owner_send(arguments)
    except ValueError:
        return False
    return True


def _valid_spawn(permits_spawn: Callable[[SpawnAgent], bool], arguments: dict[str, object]) -> bool:
    try:
        request = parse_owner_spawn(arguments)
    except ValueError:
        return False
    return permits_spawn(request)
