from collections.abc import Awaitable, Callable
from typing import Annotated

# The gateway edge for the user chat-view actions; the host capability table owns their
# strict contracts, placement and authority.
from fastapi import APIRouter, Depends, Query, Response
from pydantic import UUID7

from base.api_contracts.conversation.live_chat import ChatViewWrite
from base.api_contracts.runtime_event import AgentAlias
from meiva_meta_harness.browser_http.contracts.routes import AGENT_VIEW
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction

from .session import NodeSessions


def node_chat_view_router(
    sessions: NodeSessions,
    call_host: Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]],
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(sessions.authenticate)])

    @router.post(AGENT_VIEW)
    async def write_view(
        agent: UUID7 | AgentAlias,
        command: ChatViewWrite,
        host: Annotated[str | None, Query(max_length=128)] = None,
    ) -> Response:
        call: dict[str, object] = {
            "action": command.action,
            "agent": str(agent),
            "values": {"agent": str(agent), "command": command.model_dump(mode="json")},
        }
        if host is not None:
            call["host"] = host
        return await call_host("user-scoped", call)

    return router
