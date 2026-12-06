"""Selected-agent pending inbounds and token usage refreshed together on stream attach."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from base.agents.observation.identity import agent_exists
from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.agents.schemas import PendingInbound, TokenUsageResponse
from gateway.agents.state import get_pending_messages, get_token_usage
from gateway.http.config import gateway_state

router = APIRouter()


class ConversationSnapshotResponse(BaseModel):
    token_usage: TokenUsageResponse
    pending: list[PendingInbound]


@router.get(
    "/api/agents/{agent_id}/conversation-snapshot",
    dependencies=[Depends(deny_isolated_result_read)],
)
def get_conversation_snapshot(
    agent_id: int, request: Request, response: Response
) -> ConversationSnapshotResponse:
    with gateway_state(request).db_pool.connection() as conn:
        if not agent_exists(conn, agent_id):
            raise HTTPException(404, "Agent not found")
    return ConversationSnapshotResponse(
        token_usage=get_token_usage(agent_id, request),
        pending=get_pending_messages(agent_id, request, response),
    )
