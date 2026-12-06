"""Selected-agent pending inbounds and token usage refreshed together on stream attach."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from base.agents.history.context_response import agent_model_config
from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.agents.schemas import PendingInbound, TokenUsageResponse
from gateway.agents.state import get_pending_messages, token_usage_for_config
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
        config = agent_model_config(conn, agent_id)
    if config is None:
        raise HTTPException(404, "Agent not found")
    return ConversationSnapshotResponse(
        token_usage=token_usage_for_config(agent_id, request, config),
        pending=get_pending_messages(agent_id, request, response),
    )
