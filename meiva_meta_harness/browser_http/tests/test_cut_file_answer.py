"""A file's answer that ends before its stated length, and what the log says about it."""

import asyncio
import logging
import socket
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import TypeGuard
from uuid import UUID

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request, Response

from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.file_media import stream_file
from meiva_meta_harness.browser_http.server import EmbeddedUvicornServer, stop_browser_server
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.to_user.file_stream import FileChangedError, FileStream
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery


def _app(error: Exception) -> FastAPI:
    app = FastAPI()

    async def chunks() -> AsyncIterator[bytes]:
        yield b"one"
        raise error

    @asynccontextmanager
    async def opened(
        _agent: UUID | int, _query: FileMediaQuery, _hint: str | None = None
    ) -> AsyncGenerator[FileStream]:
        yield FileStream(200, "video/mp4", 100, chunks())

    @app.get("/media")
    async def media(request: Request) -> Response:
        query = FileMediaQuery(path="a.mp4")
        return await stream_file(request, opened, AGENT, query, asyncio.Event())

    return app


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _bound_port(sock: socket.socket) -> int:
    address = object_of(sock.getsockname)
    assert _is_object_tuple(address) and len(address) >= 2 and isinstance(address[1], int)
    return address[1]


async def _errors(
    error: Exception, http: str, caplog: pytest.LogCaptureFixture
) -> list[logging.LogRecord]:
    """Ask for a file whose reading fails with `error`; return what was logged as an error."""
    config = uvicorn.Config(_app(error), port=0, http=http, log_config=None)
    server = EmbeddedUvicornServer(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = _bound_port(server.servers[0].sockets[0])
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.RemoteProtocolError):
            _ = await client.get(f"http://127.0.0.1:{port}/media")
    await stop_browser_server(server, task)
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.parametrize("http", ["h11", "httptools"])
@pytest.mark.parametrize(
    "error",
    [FileChangedError("the file changed"), ConnectionError("peer file stream ended: ReadError")],
)
async def test_a_lost_source_is_one_warning_and_no_program_error(
    error: Exception, http: str, caplog: pytest.LogCaptureFixture
) -> None:
    assert await _errors(error, http, caplog) == []
    [warning] = [r for r in caplog.records if r.name.endswith("file_media")]
    assert str(error) in warning.getMessage() and warning.exc_info is None


@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_a_program_error_while_sending_is_still_reported(
    http: str, caplog: pytest.LogCaptureFixture
) -> None:
    bug = LookupError("a bug")
    [record] = await _errors(bug, http, caplog)
    assert record.exc_info is not None and record.exc_info[1] is bug
