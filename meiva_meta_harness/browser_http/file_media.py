"""Stream an Agent's file to the browser."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from meiva_meta_harness.domain.to_user.file_stream import FileStream
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery

_log = logging.getLogger(__name__)

type OpenFileStream = Callable[
    [UUID | int, FileMediaQuery, str | None], AbstractAsyncContextManager[FileStream]
]


class AnswerCutShortError(Exception):
    """A file's answer ends before its stated length: the file changed, or its Host went away.

    Raising is how an ASGI app has its server close the connection. The browser then asks for the
    rest."""


async def _until_lost(stream: FileStream) -> AsyncGenerator[bytes]:
    try:
        async for chunk in stream.chunks:
            yield chunk
    except ConnectionError as error:
        _log.warning("A file's answer was cut short: %s", error)
        raise AnswerCutShortError from error


class FileResponse(StreamingResponse):
    def __init__(self, stream: FileStream, upstream: AsyncExitStack) -> None:
        self.chunks = _until_lost(stream)
        # A 304 names no length: a zero would describe the cached copy as empty.
        length = {} if stream.status == 304 else {"Content-Length": str(stream.length)}
        super().__init__(
            self.chunks,
            status_code=stream.status,
            media_type=stream.content_type,
            headers={**stream.headers, **length},
        )
        self.upstream = upstream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self.chunks.aclose()
            finally:
                await self.upstream.aclose()


async def stream_file(
    request: Request,
    opener: OpenFileStream | None,
    agent: UUID | int,
    query: FileMediaQuery,
    updating: asyncio.Event,
) -> StreamingResponse:
    if opener is None or updating.is_set():
        raise HTTPException(503, "Host files are unavailable")
    async with AsyncExitStack() as stack:
        stream = await stack.enter_async_context(
            opener(agent, file_conditions(request, query), request.query_params.get("host"))
        )
        return FileResponse(stream, stack.pop_all())


def file_conditions(request: Request, query: FileMediaQuery) -> FileMediaQuery:
    conditions = {
        "range": request.headers.get("range"),
        "if_range": request.headers.get("if-range"),
        "if_none_match": ", ".join(request.headers.getlist("if-none-match")) or None,
    }
    return query.model_copy(update=conditions)
