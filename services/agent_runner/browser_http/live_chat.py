from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError

from base.api_contracts.live_chat import LiveWatchPage
from base.api_contracts.web.operator_capability import HostLocalAction

# An SSE comment lets deployed clients ignore the control frame.
_UPDATING = ": updating\n\n"

type CallHost = Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]]

_HEADERS = {"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"}


async def stream_live_chat(
    request: Request,
    call_host: CallHost,
    agent: UUID | int,
    authorized: Callable[[Request], bool],
    updating: asyncio.Event,
) -> StreamingResponse:
    async def read(cursor: str | None) -> LiveWatchPage:
        reply = await call_host(
            "operator-scoped",
            {
                "action": "timeline",
                "agent": str(agent),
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

    return StreamingResponse(
        _frames(request, authorized, first, read, updating),
        media_type="text/event-stream",
        headers=_HEADERS,
    )


async def _frames(
    request: Request,
    authorized: Callable[[Request], bool],
    first: LiveWatchPage,
    read: Callable[[str | None], Awaitable[LiveWatchPage]],
    updating: asyncio.Event,
) -> AsyncIterator[str]:
    page: LiveWatchPage | None = first
    cursor = first.cursor
    announced = False
    while authorized(request) and not await request.is_disconnected():
        if updating.is_set() and not announced:
            announced = True
            yield _UPDATING
        if page is not None:
            cursor = page.cursor
            if page.reset:
                yield "event: reset\ndata: {}\n\n"
            for item in page.events:
                yield f"event: {item.kind}\ndata: {item.model_dump_json()}\n\n"
            if not page.events and not page.reset:
                yield ": keepalive\n\n"
        page = await _read_or_update(read, cursor, None if announced else updating)
        if page is None and (announced or not updating.is_set()):
            return


async def _read_or_update(
    read: Callable[[str | None], Awaitable[LiveWatchPage]],
    cursor: str,
    updating: asyncio.Event | None,
) -> LiveWatchPage | None:
    async def next_page() -> LiveWatchPage | None:
        try:
            return await read(cursor)
        except HTTPException:
            return None

    if updating is None:
        return await next_page()
    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(next_page())
        announcement = tasks.create_task(updating.wait())
        _ = await asyncio.wait((pending, announcement), return_when=asyncio.FIRST_COMPLETED)
        if updating.is_set():
            _ = pending.cancel()
            return None
        _ = announcement.cancel()
        return pending.result()
