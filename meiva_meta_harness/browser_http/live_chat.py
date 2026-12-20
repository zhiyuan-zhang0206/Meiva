from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from base.api_contracts.conversation.live_chat import ConversationStreamUnavailableError

type OpenConversationStream = Callable[
    [UUID | int], AbstractAsyncContextManager[AsyncIterator[bytes]]
]

_HEADERS = {"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"}


class _ConversationResponse(StreamingResponse):
    def __init__(self, frames: AsyncGenerator[bytes], upstream: AsyncExitStack) -> None:
        super().__init__(frames, media_type="text/event-stream", headers=_HEADERS)
        self.upstream = upstream
        self.frames = frames

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self.frames.aclose()
            finally:
                await self.upstream.aclose()


async def stream_live_chat(
    request: Request,
    opener: OpenConversationStream | None,
    agent: UUID | int,
    authorized: Callable[[Request], bool],
    updating: asyncio.Event,
) -> StreamingResponse:
    if "last-event-id" in request.headers or request.url.query:
        raise HTTPException(400, "Live Chat streams do not accept replay parameters")
    if updating.is_set():
        return StreamingResponse(
            iter((b": updating\n\n",)), media_type="text/event-stream", headers=_HEADERS
        )
    if opener is None:
        raise HTTPException(503, "Live Chat stream is unavailable")
    async with AsyncExitStack() as stack:
        try:
            upstream = await stack.enter_async_context(opener(agent))
        except ConversationStreamUnavailableError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        return _ConversationResponse(
            _frames(upstream, lambda: authorized(request), updating), stack.pop_all()
        )


async def _next_frame(frames: AsyncIterator[bytes], updating: asyncio.Event) -> bytes:
    async def read() -> bytes:
        try:
            return await anext(frames, b"")
        except ConnectionError:
            return b""

    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(read())
        announcement = tasks.create_task(updating.wait())
        _ = await asyncio.wait((announcement, pending), return_when=asyncio.FIRST_COMPLETED)
        if announcement.done():
            _ = pending.cancel()
            return b": updating\n\n"
        _ = announcement.cancel()
        return pending.result()


async def _frames(
    frames: AsyncIterator[bytes], authorized: Callable[[], bool], updating: asyncio.Event
) -> AsyncGenerator[bytes]:
    while authorized():
        frame = await _next_frame(frames, updating)
        if not frame or not authorized():
            return
        yield frame
        if frame == b": updating\n\n":
            return
