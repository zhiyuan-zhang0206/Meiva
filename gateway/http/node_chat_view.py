from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import UUID7

from base.api_contracts.live_chat import ChatViewWrite
from base.api_contracts.runtime_event import MAX_SEQ

from .node_session import NodeSessions


def node_chat_view_router(
    sessions: NodeSessions,
    call_owner: Callable[[str, dict[str, object]], Awaitable[Response]],
) -> APIRouter:
    router = APIRouter(prefix="/api/node/agents", dependencies=[Depends(sessions.authenticate)])

    @router.post("/{agent}/view")
    async def write_view(
        agent: UUID7, command: ChatViewWrite, generation: Annotated[int, Query(ge=0, le=MAX_SEQ)]
    ) -> Response:
        return await call_owner(
            "operator-scoped",
            {
                "action": command.action,
                "agent": str(agent),
                "generation": generation,
                "values": {"agent": str(agent), "command": command.model_dump(mode="json")},
            },
        )

    return router
