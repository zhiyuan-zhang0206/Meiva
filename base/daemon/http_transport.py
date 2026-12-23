"""Settings-free HTTP transport shared by normal and bootstrap daemon modes.

Callers validate their own unit/image and provide explicit bind/auth policy.
This transport never initializes Settings, registers a unit, or opens a database.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
import math
import re
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Self

from base.host.net.auth import verify_bearer_digest

RouteHandler = Callable[[bytes], Awaitable[tuple[int, bytes, str]]]


# meiva:link meiva_meta_harness/agent_host/daemon/docs/http-transport.md
@dataclass(frozen=True, slots=True)
class IteratorBody:
    chunks: AsyncIterator[bytes]
    close: Callable[[], Awaitable[None]]
    # How long one write may stay blocked; None keeps the transport's own limit. A reader that
    # pauses on purpose (a paused video) needs longer. A closed connection ends the stream anyway.
    write_timeout_s: float | None = None


# meiva:note
# What the transport serves: a route answers status, body and content type, and may add response
# headers as a fourth element. The body is bytes held in memory or an `IteratorBody` streamed
# in chunks. Every `RouteHandler` is one.
RouteAnswer = (
    tuple[int, bytes | IteratorBody, str] | tuple[int, bytes | IteratorBody, str, Mapping[str, str]]
)
ServedRoute = Callable[[bytes], Awaitable[RouteAnswer]]
BearerRoute = Callable[[str | None, bytes], Awaitable[RouteAnswer]]
_MAX_BODY_BYTES = 64 * 1024
_FIELD_NAME = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_MAX_LENGTH_DIGITS = 18
_log = logging.getLogger("base.daemon.http_transport")

# meiva:link meiva_meta_harness/agent_host/daemon/docs/http-transport.md
_HEAD_TIMEOUT_S = 2.0
_BODY_TIMEOUT_S = 10.0
_WRITE_BLOCKED_TIMEOUT_S = 30.0
_DRAIN_TIMEOUT_S = 5.0

GZIP_MIN_BYTES = 1024
GZIP_LEVEL = 5
GZIP_OFFLOAD_BYTES = 128 * 1024
_GZIP_CONTENT_TYPES = ("application/json", "text/")
_POLL_S = 1.0
_REASONS = {
    200: "OK",
    206: "Partial Content",
    304: "Not Modified",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    413: "Payload Too Large",
    416: "Range Not Satisfiable",
    422: "Unprocessable Content",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


# meiva:link meiva_meta_harness/agent_host/daemon/docs/http-transport.md
@dataclass(frozen=True, slots=True)
class KeepAlive:
    idle_seconds: float = 30.0
    max_requests: int = 100

    def __post_init__(self) -> None:
        if self.idle_seconds <= 0 or self.max_requests <= 0:
            raise ValueError("keep-alive bounds must be positive")


@dataclass(frozen=True, slots=True)
class _Response:
    status: int
    body: bytes | IteratorBody
    content_type: str
    headers: Mapping[str, str] = field(default_factory=dict[str, str])
    drained: bool = False

    def framing(self) -> bytes:
        if isinstance(self.body, IteratorBody):
            return b"Transfer-Encoding: chunked\r\n"
        length = len(self.body)
        return f"Content-Length: {length}\r\n".encode("ascii")


class _BadFramingError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _Request:
    method: str
    path: str
    version: str
    header_lines: list[bytes]
    content_length: int

    @classmethod
    def parse(cls, head: bytes) -> _Request:
        header_lines = head.split(b"\r\n")
        parts = header_lines[0].decode("ascii", errors="replace").split(" ")
        return cls(
            parts[0],
            parts[1] if len(parts) > 1 else "",
            parts[2] if len(parts) > 2 else "",
            header_lines,
            _content_length(header_lines),
        )

    @property
    def wants_keep_alive(self) -> bool:
        if self.version != "HTTP/1.1":
            return False
        tokens = (
            token.strip().lower()
            for line in self.header_lines[1:]
            if line.lower().startswith(b"connection:")
            for token in line.split(b":", 1)[1].decode("latin-1").split(",")
        )
        return "close" not in tokens


@dataclass(frozen=True, slots=True)
class _Served:
    routes: Mapping[tuple[str, str], ServedRoute]
    bearer_routes: Mapping[tuple[str, str], BearerRoute]
    health_response: Callable[[], tuple[int, bytes]]
    auth_digests: frozenset[str] | None
    body_limits: Mapping[tuple[str, str], int]
    body_slots: Mapping[tuple[str, str], asyncio.Semaphore]
    keep_alive: KeepAlive | None
    gzip_routes: frozenset[tuple[str, str]]
    stopping: asyncio.Event


def _header_value(header_lines: list[bytes], name: bytes) -> str | None:
    """Extract a header value by (case-insensitive) name from raw request lines.
    `header_lines[0]` is the request line, so the scan starts at index 1."""
    prefix = name.lower() + b":"
    for h in header_lines[1:]:
        if h.lower().startswith(prefix):
            return h.split(b":", 1)[1].strip().decode("latin-1")
    return None


def _refuse_ambiguous_lines(header_lines: list[bytes]) -> None:
    if any(b"\n" in line or b"\r" in line for line in header_lines):
        raise _BadFramingError("a bare line feed or carriage return in the header")
    for h in header_lines[1:]:
        name, colon, _ = h.partition(b":")
        if h and not (colon and _FIELD_NAME.fullmatch(name)):
            raise _BadFramingError("a header line without a token name before the colon")
        if name.lower() == b"transfer-encoding":
            raise _BadFramingError("Transfer-Encoding is not supported")


def _content_length(header_lines: list[bytes]) -> int:
    """Declared body size: 0 when absent.

    A request that cannot be framed (a line ending other than CRLF, which two parsers may split
    differently; a repeated or non-numeric `Content-Length`; any `Transfer-Encoding`, which this
    transport does not decode) raises `_BadFramingError`: guessing "no body" would leave the
    body's bytes in the stream to be read as the next request, which on a reused connection is
    request smuggling."""
    _refuse_ambiguous_lines(header_lines)
    declared = [
        h.split(b":", 1)[1].strip()
        for h in header_lines[1:]
        if h.lower().startswith(b"content-length:")
    ]
    if not declared:
        return 0
    if len(declared) > 1 or len(declared[0]) > _MAX_LENGTH_DIGITS:
        raise _BadFramingError("Content-Length must be one decimal number")
    if not (declared[0].isascii() and declared[0].isdigit()):
        raise _BadFramingError("Content-Length must be one decimal number")
    return int(declared[0])


def _accepts_gzip(header_lines: list[bytes]) -> bool:
    for token in (_header_value(header_lines, b"accept-encoding") or "").split(","):
        name, _, parameters = token.partition(";")
        if name.strip().lower() != "gzip":
            continue
        quality = parameters.replace(" ", "").lower()
        return not (quality.startswith("q=") and quality[2:].strip("0.") == "")
    return False


def _gzip_candidate(response: _Response) -> bool:
    return (
        response.status == 200
        and isinstance(response.body, bytes)
        and len(response.body) >= GZIP_MIN_BYTES
        and response.content_type.lower().startswith(_GZIP_CONTENT_TYPES)
        and not any(name.lower() == "content-encoding" for name in response.headers)
    )


async def _encoded(request: _Request, response: _Response, served: _Served) -> _Response:
    body = response.body
    if (request.method, request.path) not in served.gzip_routes:
        return response
    if not isinstance(body, bytes) or not _gzip_candidate(response):
        return response
    if not _accepts_gzip(request.header_lines):
        return response
    if len(body) >= GZIP_OFFLOAD_BYTES:
        packed = await asyncio.to_thread(gzip.compress, body, GZIP_LEVEL, mtime=0)
    else:
        packed = gzip.compress(body, GZIP_LEVEL, mtime=0)
    if len(packed) >= len(body):
        return response
    headers = {**response.headers, "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
    return replace(response, body=packed, headers=headers)


def _response(
    status: int,
    body: bytes | IteratorBody,
    content_type: str,
    headers: Mapping[str, str] | None = None,
) -> _Response:
    return _Response(status, body, content_type, headers or {})


def _json_response(status: int, payload: Mapping[str, str]) -> _Response:
    return _response(status, json.dumps(payload).encode(), "application/json")


def _head(response: _Response, *, keep_alive: bool) -> bytes:
    extra = "".join(f"{name}: {value}\r\n" for name, value in response.headers.items())
    connection = "keep-alive" if keep_alive else "close"
    reason = _REASONS.get(response.status, "Unknown")
    return (
        f"HTTP/1.1 {response.status} {reason}\r\n".encode("ascii")
        + f"Content-Type: {response.content_type}\r\n".encode("ascii")
        + response.framing()
        + extra.encode("ascii")
        + f"Connection: {connection}\r\n\r\n".encode("ascii")
    )


async def _routed_response(
    reader: asyncio.StreamReader, request: _Request, served: _Served
) -> _Response:
    """Read the capped POST body and answer the request from health, the routes, or 404."""
    route = (request.method, request.path)
    if route == ("GET", "/healthz"):
        status, healthz_body = served.health_response()
        return _response(status, healthz_body, "application/json")
    if route not in served.routes and route not in served.bearer_routes:
        return _response(404, b"", "text/plain")
    authorization = _header_value(request.header_lines, b"authorization")
    if served.auth_digests is not None and not verify_bearer_digest(
        authorization, served.auth_digests
    ):
        return _json_response(401, {"error": "unauthorized"})
    limit = served.body_limits.get(route, _MAX_BODY_BYTES)
    if request.content_length > limit:
        message = f"body too large: {request.content_length} > {limit}"
        return _json_response(400, {"error": message})
    return await _dispatch_with_slot(reader, request.content_length, route, served, authorization)


async def _dispatch_with_slot(
    reader: asyncio.StreamReader,
    length: int,
    route: tuple[str, str],
    served: _Served,
    authorization: str | None,
) -> _Response:
    bearer_route = served.bearer_routes.get(route)
    handler = served.routes[route] if bearer_route is None else partial(bearer_route, authorization)
    gate = served.body_slots.get(route)
    if gate is None:
        return await _read_and_dispatch(reader, length, handler, route)
    if gate.locked():
        return _json_response(503, {"error": "route is busy"})
    async with gate:
        return await _read_and_dispatch(reader, length, handler, route)


async def _read_and_dispatch(
    reader: asyncio.StreamReader, length: int, handler: ServedRoute, route: tuple[str, str]
) -> _Response:
    body_bytes = b""
    if length > 0:
        body_bytes = await asyncio.wait_for(reader.readexactly(length), timeout=_BODY_TIMEOUT_S)
    try:
        status, body, content_type, *headers = await handler(body_bytes)
        answer = _response(status, body, content_type, headers[0] if headers else None)
    except Exception as exc:
        _log.exception("[http_transport] route %s %s handler raised", *route)
        answer = _json_response(500, {"error": type(exc).__name__})
    return _Response(answer.status, answer.body, answer.content_type, answer.headers, drained=True)


async def _write(writer: asyncio.StreamWriter, data: bytes, timeout_s: float | None = None) -> None:
    writer.write(data)
    await asyncio.wait_for(writer.drain(), timeout=timeout_s or _WRITE_BLOCKED_TIMEOUT_S)


async def _send(writer: asyncio.StreamWriter, response: _Response, *, keep_alive: bool) -> bool:
    head = _head(response, keep_alive=keep_alive)
    body = response.body
    if isinstance(body, bytes):
        await _write(writer, head + body)
        return True
    await _write(writer, head)
    async for chunk in body.chunks:
        if chunk:
            framed = f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
            await _write(writer, framed, body.write_timeout_s)
    await _write(writer, b"0\r\n\r\n", body.write_timeout_s)
    return True


async def _read_head(
    reader: asyncio.StreamReader, *, timeout_s: float, serving: Callable[[], bool]
) -> bytes | None:
    with contextlib.suppress(
        TimeoutError, asyncio.IncompleteReadError, ConnectionError, asyncio.LimitOverrunError
    ):
        for _ in range(max(1, math.ceil(timeout_s / _POLL_S))):
            if not serving():
                return None
            try:
                return await asyncio.wait_for(
                    reader.readuntil(b"\r\n\r\n"), timeout=min(timeout_s, _POLL_S)
                )
            except TimeoutError:
                continue
    return None


def _always() -> bool:
    return True


def _reusable(request: _Request, response: _Response, served: _Served, *, nth: int) -> bool:
    keep_alive = served.keep_alive
    return (
        keep_alive is not None
        and not isinstance(response.body, IteratorBody)
        and response.status < 400
        and nth + 1 < keep_alive.max_requests
        and not served.stopping.is_set()
        and request.wants_keep_alive
        and (response.drained or request.content_length == 0)
    )


async def _exchange(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    head: bytes,
    served: _Served,
    *,
    nth: int,
) -> bool:
    try:
        request = _Request.parse(head)
        response = await _encoded(request, await _routed_response(reader, request, served), served)
        reusable = _reusable(request, response, served, nth=nth)
    except _BadFramingError as exc:
        response = _json_response(400, {"error": str(exc)})
        reusable = False
    if isinstance(response.body, IteratorBody):
        await _send_iterator(reader, writer, response, response.body, stopping=served.stopping)
        return False
    return await _send(writer, response, keep_alive=reusable) and reusable


async def _stream(writer: asyncio.StreamWriter, response: _Response) -> None:
    _ = await _send(writer, response, keep_alive=False)
    writer.close()
    await writer.wait_closed()


# meiva:note
# A stream may have no end of its own, and its reader may have paused, so it is cut when the server
# stops: closing the server waits for every open connection, and one viewer would keep the process
# from exiting. Until the last byte has left, the stream is not over.
async def _send_iterator(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    response: _Response,
    body: IteratorBody,
    *,
    stopping: asyncio.Event,
) -> None:
    try:
        async with asyncio.TaskGroup() as tasks:
            disconnect = tasks.create_task(reader.read(1))
            send = tasks.create_task(_stream(writer, response))
            stopped = tasks.create_task(stopping.wait())
            running = (disconnect, send, stopped)
            _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            sent = send.done()
            for task in running:
                _ = task.cancel()
        if not sent:
            raise ConnectionAbortedError("the stream was cut off")
    finally:
        await body.close()


async def _serve_connection(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, served: _Served
) -> None:
    keep_alive = served.keep_alive
    for nth in range(1 if keep_alive is None else keep_alive.max_requests):
        waiting_for_next = nth > 0 and keep_alive is not None
        head = await _read_head(
            reader,
            timeout_s=keep_alive.idle_seconds
            if waiting_for_next and keep_alive
            else _HEAD_TIMEOUT_S,
            serving=(lambda: not served.stopping.is_set()) if waiting_for_next else _always,
        )
        if head is None or not await _exchange(reader, writer, head, served, nth=nth):
            return


@dataclass(frozen=True, slots=True)
class DaemonServer:
    """A bound listener and the connections it accepted, which end with it."""

    listener: asyncio.Server
    connections: set[asyncio.Task[None]]
    stopping: asyncio.Event
    drain_s: float

    @property
    def sockets(self) -> tuple[socket.socket, ...]:
        return self.listener.sockets

    def close(self) -> None:
        """Accept nothing more, and cut the streams and the idle connections."""
        self.listener.close()
        self.stopping.set()

    async def wait_closed(self) -> None:
        """After `close`: give the answers in progress `drain_s` to finish, then cut them too."""
        if self.connections:
            _, late = await asyncio.wait(self.connections, timeout=self.drain_s)
            for connection in late:
                _ = connection.cancel()
            _ = await asyncio.gather(*late, return_exceptions=True)
        await self.listener.wait_closed()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.close()
        await self.wait_closed()


async def start_daemon_http(
    *,
    host: str,
    port: int,
    health_response: Callable[[], tuple[int, bytes]],
    extra_routes: Mapping[tuple[str, str], ServedRoute] | None = None,
    bearer_routes: Mapping[tuple[str, str], BearerRoute] | None = None,
    auth_digests: frozenset[str] | None = None,
    body_limits: Mapping[tuple[str, str], int] | None = None,
    body_slots: Mapping[tuple[str, str], asyncio.Semaphore] | None = None,
    keep_alive: KeepAlive | None = None,
    gzip_routes: frozenset[tuple[str, str]] = frozenset(),
    drain_s: float = _DRAIN_TIMEOUT_S,
) -> DaemonServer:
    """Bind only the explicitly supplied routes and health response."""
    stopping = asyncio.Event()
    connections: set[asyncio.Task[None]] = set()
    served = _Served(
        routes=dict(extra_routes) if extra_routes else {},
        bearer_routes=dict(bearer_routes or {}),
        health_response=health_response,
        auth_digests=auth_digests,
        body_limits=dict(body_limits or {}),
        body_slots=dict(body_slots or {}),
        keep_alive=keep_alive,
        gzip_routes=gzip_routes,
        stopping=stopping,
    )

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        closed = False
        try:
            # Client disconnected early / did not send valid HTTP — silent drop;
            # the caller (healthcheck / SDK) takes the outer fallback.
            with contextlib.suppress(
                TimeoutError,
                asyncio.IncompleteReadError,
                ConnectionError,
                asyncio.LimitOverrunError,
            ):
                if not stopping.is_set():
                    await _serve_connection(reader, writer, served)
                    writer.close()
                    await writer.wait_closed()
                    closed = True
        finally:
            if not closed:
                writer.transport.abort()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connection = asyncio.create_task(handle(reader, writer))
        connections.add(connection)
        connection.add_done_callback(connections.discard)

    # Default bind 127.0.0.1 — healthcheck / local RPC; no LAN port. The
    # ops server overrides host=0.0.0.0 so the gateway can
    # reach its POST /ops route over the private network (same posture as the gateway).
    listener = await asyncio.start_server(accept, host=host, port=port)
    return DaemonServer(listener, connections, stopping, drain_s)
