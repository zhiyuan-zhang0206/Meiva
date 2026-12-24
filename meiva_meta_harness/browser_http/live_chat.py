from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from base.api_contracts.conversation.live_chat import ConversationStreamUnavailableError
from base.api_contracts.runtime_event import MAX_SEQ
from meiva_meta_harness.domain.to_user.file_watch import WatchTarget, parse_watch

type OpenConversationStream = Callable[
    [UUID | int, int | None, str | None, tuple[WatchTarget, ...]],
    AbstractAsyncContextManager[AsyncIterator[bytes]],
]

type OpenRosterStream = Callable[[str | None], AbstractAsyncContextManager[AsyncIterator[bytes]]]

_HEADERS = {"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"}


def _parse_cursor_int(raw: str) -> int:
    if not raw or not raw.isascii() or not raw.isdecimal():
        raise HTTPException(400, "Invalid stream replay cursor")
    if len(raw) > 1 and raw.startswith("0"):
        raise HTTPException(400, "Invalid stream replay cursor")
    parsed = int(raw)
    if parsed > MAX_SEQ:
        raise HTTPException(400, "Invalid stream replay cursor")
    return parsed


def parse_after_rev(request: Request) -> int | None:
    """Parse `Last-Event-ID` (preferred) or `?after_rev=<Seq>`, failing closed with HTTP 400."""
    query_params = request.query_params.multi_items()
    if any(name not in {"after_rev", "host", "watch"} for name, _ in query_params):
        raise HTTPException(400, "Unsupported Live Chat stream query parameter")
    after_values = [value for name, value in query_params if name == "after_rev"]
    if len(after_values) > 1:
        raise HTTPException(400, "Duplicate after_rev query parameter")
    header_raw = request.headers.get("last-event-id")
    raw = header_raw if header_raw is not None else (after_values[0] if after_values else None)
    return None if raw is None else _parse_cursor_int(raw)


def _parse_watched(request: Request) -> tuple[WatchTarget, ...]:
    try:
        return parse_watch(request.query_params.getlist("watch"))
    except ValueError as exc:
        raise HTTPException(400, "Invalid watched files") from exc


class _HeldResponse(StreamingResponse):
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
    after_rev = parse_after_rev(request)
    watch = _parse_watched(request)
    if updating.is_set():
        raise HTTPException(503, "Live Chat stream is unavailable")
    if opener is None:
        raise HTTPException(503, "Live Chat stream is unavailable")
    async with AsyncExitStack() as stack:
        try:
            upstream = await stack.enter_async_context(
                opener(agent, after_rev, request.query_params.get("host"), watch)
            )
        except ConversationStreamUnavailableError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        return _HeldResponse(
            _frames(upstream, lambda: asyncio.to_thread(authorized, request), updating),
            stack.pop_all(),
        )


async def stream_roster(
    request: Request,
    opener: OpenRosterStream | None,
    focus: str | None,
    authorized: Callable[[Request], bool],
    updating: asyncio.Event,
) -> StreamingResponse:
    if updating.is_set() or opener is None:
        raise HTTPException(503, "The Agent list stream is unavailable")
    async with AsyncExitStack() as stack:
        try:
            upstream = await stack.enter_async_context(opener(focus))
        except ValueError as exc:
            raise HTTPException(400, "Invalid Agent focus") from exc
        return _HeldResponse(
            _frames(upstream, lambda: asyncio.to_thread(authorized, request), updating),
            stack.pop_all(),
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
            return b""
        _ = announcement.cancel()
        return pending.result()


async def _frames(
    frames: AsyncIterator[bytes],
    authorized: Callable[[], Awaitable[bool]],
    updating: asyncio.Event,
) -> AsyncGenerator[bytes]:
    while frame := await _next_frame(frames, updating):
        if not await authorized():
            return
        yield frame
