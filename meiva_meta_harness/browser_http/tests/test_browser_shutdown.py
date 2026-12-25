import asyncio
import socket
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic
from typing import TypeGuard
from uuid import UUID

import pytest
import uvicorn
from fastapi import FastAPI, Request, Response

from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.file_media import stream_file
from meiva_meta_harness.browser_http.server import stop_browser_server
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.to_user.file_stream import FileStream
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery


class _Served:
    def __init__(self) -> None:
        self.server = uvicorn.Server(uvicorn.Config(self._app(), port=0, log_level="critical"))
        self.entered = asyncio.Event()
        self.closed = asyncio.Event()
        self.left = asyncio.Event()

    async def _silent(self) -> AsyncIterator[bytes]:
        yield b"one"
        await asyncio.Future[None]()

    async def _endless(self) -> AsyncIterator[bytes]:
        while True:
            # A read of a real file always waits for its worker thread.
            await asyncio.sleep(0)
            yield b"A" * (256 << 10)

    def _app(self) -> FastAPI:
        app = FastAPI()

        @asynccontextmanager
        async def opened(
            _agent: UUID | int, query: FileMediaQuery, _hint: str | None = None
        ) -> AsyncGenerator[FileStream]:
            chunks = self._silent() if query.path == "silent" else self._endless()
            try:
                yield FileStream(200, "video/mp4", 1 << 40, chunks)
            finally:
                self.closed.set()

        @app.get("/media/{path}")
        async def media(request: Request, path: str) -> Response:
            query = FileMediaQuery(path=path)
            return await stream_file(request, opened, AGENT, query, asyncio.Event())

        @app.get("/slow/{seconds}")
        async def slow(seconds: float) -> Response:
            self.entered.set()
            try:
                await asyncio.sleep(seconds)
            finally:
                self.left.set()
            return Response(b"done")

        return app


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _bound_port(sock: socket.socket) -> int:
    address = object_of(sock.getsockname)
    assert _is_object_tuple(address) and len(address) >= 2 and isinstance(address[1], int)
    return address[1]


@asynccontextmanager
async def _asked(
    path: str,
) -> AsyncGenerator[tuple[_Served, asyncio.Task[None], asyncio.StreamReader]]:
    served = _Served()
    task = asyncio.create_task(served.server.serve())
    while not served.server.started:
        await asyncio.sleep(0.01)
    port = _bound_port(served.server.servers[0].sockets[0])
    reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=4096)
    writer.write(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    try:
        yield served, task, reader
    finally:
        writer.transport.abort()


@pytest.mark.parametrize("path", ["silent", "paused"])
async def test_stopping_cuts_an_open_stream_and_releases_its_file(path: str) -> None:
    async with _asked(f"/media/{path}") as (served, task, reader):
        _ = await reader.readuntil(b"\r\n\r\n")
        await asyncio.sleep(0.1)
        started = monotonic()
        await stop_browser_server(served.server, task)
        # timing-guard: waiting out the 5 s grace gives the same end state, only later
        assert monotonic() - started < 1.5
        assert served.closed.is_set() and task.done()
        assert not served.server.server_state.tasks


async def test_stopping_lets_an_answer_in_progress_finish() -> None:
    async with _asked("/slow/0.4") as (served, task, reader):
        _ = await served.entered.wait()
        await stop_browser_server(served.server, task)
        assert (await reader.read()).endswith(b"done")


async def test_stopping_does_not_leave_a_stuck_request_behind() -> None:
    async with _asked("/slow/60") as (served, task, reader):
        _ = await served.entered.wait()
        await stop_browser_server(served.server, task, drain_s=0.3)
        assert served.left.is_set() and task.done()
        with pytest.raises((ConnectionError, asyncio.IncompleteReadError)):
            _ = await reader.readexactly(1)
