"""Move an Agent between Hosts for the browser: the command's progress lines as they come."""

import asyncio
import json
from uuid import UUID

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from base.api_contracts.web.submissions import MoveSubmission
from base.daemon.http_transport import IteratorBody, ServedRoute

_HEADERS = {"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"}


async def stream_move(
    command: ServedRoute | None,
    agent: UUID | int,
    submission: MoveSubmission,
    updating: asyncio.Event,
) -> StreamingResponse:
    """The Host's move command, which the CLI uses too. Going away does not stop the move."""
    if command is None or updating.is_set():
        raise HTTPException(503, "Moving an Agent is unavailable")
    request = {
        "agent": agent if isinstance(agent, int) else str(agent),
        **submission.model_dump(exclude_none=True),
    }
    answer = await command(json.dumps(request).encode())
    status, body, content_type = answer[:3]
    if not isinstance(body, IteratorBody):
        raise HTTPException(status, "The move request was refused")
    return StreamingResponse(
        body.chunks,
        status_code=status,
        media_type=content_type,
        headers=_HEADERS,
        background=BackgroundTask(body.close),
    )
