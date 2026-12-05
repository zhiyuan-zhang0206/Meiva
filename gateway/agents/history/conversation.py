"""Conversation snapshot endpoint — /api/agents/{agent_id}/conversation-snapshot.

One read for the selected agent's switch refresh (an earlier task batch 2): after
the detail stream re-attaches, the frontend reconciles its three conversation
read models — the head timeline window, token usage, and pending inbounds —
with a single request instead of three per-model trailing reads. The payloads
are the SAME shapes the standalone endpoints serve; this route composes them,
and those endpoints stay authoritative for first paint and their own readers.
The timeline and token-usage sections share one live-checkpoint load, the
dominant cost of both.
"""

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.agents.history.timeline import (
    TimelineResponse,
    head_timeline,
    load_current_source,
)
from gateway.agents.schemas import PendingInbound, TokenUsageResponse
from gateway.agents.state import get_pending_messages, get_token_usage, token_usage_response
from gateway.http.config import gateway_state
from gateway.message_admission.harness import agent_harness

router = APIRouter()


class ConversationSnapshotResponse(BaseModel):
    """The selected agent's three conversation read models, one point in time.

    `timeline` carries the same head window `GET .../timeline` serves (no
    cursor); `token_usage` and `pending` mirror their standalone endpoints
    section-for-section (drift is caught by the side-by-side contract test).
    """

    timeline: TimelineResponse
    token_usage: TokenUsageResponse
    pending: list[PendingInbound]


@router.get(
    "/api/agents/{agent_id}/conversation-snapshot",
    dependencies=[Depends(deny_isolated_result_read)],
)
def get_conversation_snapshot(
    agent_id: int, request: Request, *, include_timeline: bool = True
) -> ConversationSnapshotResponse:
    """Compose the three conversation reads in one round trip.

    Calls the functions the standalone routes are built from — no duplicated
    logic — over one deserialized checkpoint. A nonexistent an agents
    through the timeline read, matching `GET .../timeline` (token usage and
    pending tolerate absence, but are not reached then).
    """
    with gateway_state(request).db_pool.connection() as conn:
        harness = agent_harness(conn, agent_id)
    if not include_timeline:
        return ConversationSnapshotResponse(
            timeline=TimelineResponse(items=[], msg_count=0, has_more=False),
            token_usage=get_token_usage(agent_id, request),
            pending=get_pending_messages(agent_id, request),
        )
    source = None if harness != "meiva" else load_current_source(request, agent_id)
    messages = () if source is None else source.messages
    return ConversationSnapshotResponse(
        timeline=head_timeline(agent_id, request, source),
        token_usage=token_usage_response(agent_id, request, messages),
        pending=get_pending_messages(agent_id, request),
    )
