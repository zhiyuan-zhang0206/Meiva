from collections.abc import Awaitable, Callable

# The gateway edge for the user chat-view actions; the host capability table owns their
# strict contracts, placement and authority.
from fastapi import APIRouter, Depends, Response
from pydantic import UUID7

from base.api_contracts.conversation.live_chat import ChatViewWrite
from meiva_meta_harness.browser_http.contracts.routes import AGENT_VIEW
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction

from .session import NodeSessions


def node_chat_view_router(
    sessions: NodeSessions,
    call_host: Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]],
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(sessions.authenticate)])

    @router.post(AGENT_VIEW)
    async def write_view(agent: UUID7, command: ChatViewWrite) -> Response:
        return await call_host(
            "user-scoped",
            {
                "action": command.action,
                "agent": str(agent),
                "values": {"agent": str(agent), "command": command.model_dump(mode="json")},
            },
        )

    return router
