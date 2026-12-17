from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError

from base.api_contracts.live_chat import LiveWatchPage

type CallHost = Callable[[str, dict[str, object]], Awaitable[Response]]

_HEADERS = {"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"}


async def stream_live_chat(
    request: Request,
    call_host: CallHost,
    agent: UUID | int,
    generation: int,
    authorized: Callable[[Request], bool],
) -> StreamingResponse:
    async def read(cursor: str | None) -> LiveWatchPage:
        reply = await call_host(
            "operator-scoped",
            {
                "action": "timeline",
                "agent": str(agent),
                "generation": generation,
                "values": {"agent": str(agent), "watch": {"cursor": cursor}},
            },
        )
        if reply.status_code != 200:
            raise HTTPException(reply.status_code, "Live Chat stream is unavailable")
        try:
            return LiveWatchPage.model_validate_json(bytes(reply.body))
        except ValidationError:
            raise HTTPException(503, "Live Chat stream is unavailable") from None

    first = await read(None)
    if not first.reset or first.events:
        raise HTTPException(503, "Live Chat stream failed to establish a current cursor")

    async def frames() -> AsyncIterator[str]:
        page = first
        while authorized(request) and not await request.is_disconnected():
            if page.reset:
                yield "event: reset\ndata: {}\n\n"
            for item in page.events:
                yield f"event: {item.kind}\ndata: {item.model_dump_json()}\n\n"
            if not page.events and not page.reset:
                yield ": keepalive\n\n"
            try:
                page = await read(page.cursor)
            except HTTPException:
                break

    return StreamingResponse(frames(), media_type="text/event-stream", headers=_HEADERS)
