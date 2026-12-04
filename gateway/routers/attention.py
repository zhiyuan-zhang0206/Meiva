# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

import asyncio
from datetime import datetime

import psycopg
from fastapi import APIRouter, Request, Response
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field

from base.agents.inbox.attention.store import record_focus
from gateway.http.config import gateway_clock, gateway_state
from gateway.http.middleware.error_envelope import error_response

router = APIRouter()


class AttentionFocusIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra={
            "description": (
                "One change of what the console shows the user, or the same state again as a "
                "heartbeat. The unload beacon sends the same body as an application/json Blob."
            )
        },
    )

    client_id: str = Field(min_length=1, max_length=64, description="Per-tab random id.")
    agent_id: int | None = Field(
        gt=0, description="The agent in view, or null when the user looks at no agent."
    )


@router.post(
    "/api/attention/focus",
    status_code=204,
    response_class=Response,
    description=(
        "Record what the web console shows the user: the agent in view (or null) for one tab. "
        "204 on success, 404 for an unknown agent, 422 for a malformed body."
    ),
)
async def post_attention_focus(body: AttentionFocusIn, request: Request) -> Response:
    try:
        await asyncio.to_thread(
            _record, gateway_state(request).db_pool, body, gateway_clock(request).now()
        )
    except psycopg.errors.ForeignKeyViolation:
        return error_response(
            request,
            code="agent_not_found",
            status=404,
            detail=f"agent {body.agent_id} does not exist",
            retryable=False,
        )
    return Response(status_code=204)


def _record(pool: ConnectionPool, body: AttentionFocusIn, at: datetime) -> None:
    with pool.connection() as conn:
        record_focus(conn, client_id=body.client_id, agent_id=body.agent_id, at=at)
