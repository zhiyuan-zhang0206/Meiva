"""JSON-RPC over a verified, existing app-server connection."""

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol

from .frames import (
    ClosedHandler,
    JsonObject,
    JsonRpcError,
    Notification,
    NotificationHandler,
    Reply,
    RequestHandler,
    RequestParams,
    ServerRequest,
    TransportClosedError,
    classify,
    encode,
    notification_frame,
    request_frame,
)


class DaemonSocket(Protocol):
    def recv(self) -> Awaitable[str | bytes]: ...
    def send(self, data: str, /) -> Awaitable[None]: ...
    def close(self) -> Awaitable[None]: ...


@dataclass(frozen=True, slots=True)
class DaemonConnection:
    socket: DaemonSocket
    pid: int


class DaemonAppServer:
    def __init__(
        self, connect: Callable[[], Awaitable[DaemonConnection]], *, timeout: float = 15
    ) -> None:
        self._connect = connect
        self._timeout = timeout
        self._connection: DaemonConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._tasks = asyncio.TaskGroup()
        self._pending: dict[int, asyncio.Future[Reply]] = {}
        self._next_id = 0
        self._notification: NotificationHandler | None = None
        self._request: RequestHandler | None = None
        self._closed: ClosedHandler | None = None
        self._failure: str | None = None

    @property
    def pid(self) -> int | None:
        return None if self._connection is None else self._connection.pid

    @property
    def returncode(self) -> None:
        return None

    def on_notification(self, handler: NotificationHandler | None) -> None:
        self._notification = handler

    def on_request(self, handler: RequestHandler | None) -> None:
        self._request = handler

    def on_closed(self, handler: ClosedHandler | None) -> None:
        self._closed = handler

    async def start(self) -> None:
        if self._connection is not None:
            raise RuntimeError("Daemon transport already started")
        self._connection = await self._connect()
        _ = await self._tasks.__aenter__()
        self._reader = self._tasks.create_task(self._read(self._connection.socket))

    async def _send(self, frame: JsonObject) -> None:
        if self._connection is None or self._failure is not None:
            raise TransportClosedError(self._failure or "Daemon transport is not connected")
        _ = frame.pop("jsonrpc", None)
        await self._connection.socket.send(encode(frame).decode().rstrip("\n"))

    async def notify(self, method: str, params: RequestParams | None = None) -> None:
        await self._send(notification_frame(method, params))

    async def request(
        self, method: str, params: RequestParams, *, timeout: float | None = None
    ) -> JsonObject:
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Reply] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            async with asyncio.timeout(self._timeout if timeout is None else timeout):
                await self._send(request_frame(request_id, method, params))
                result = (await future).outcome()
        finally:
            _ = self._pending.pop(request_id)
        if isinstance(result, JsonRpcError):
            raise result
        return result

    async def _dispatch(self, frame: Reply | Notification | ServerRequest | None) -> None:
        match frame:
            case Reply(request_id=ident):
                pending = self._pending.get(ident)
                if pending is not None and not pending.done():
                    pending.set_result(frame)
            case Notification(method=method, params=params) if self._notification is not None:
                self._notification(method, params)
            case ServerRequest(method=method, params=params) if self._request is not None:
                answer = self._request(method, params)
                await self._send(
                    frame.answered(await answer if inspect.isawaitable(answer) else answer)
                )
            case None:
                raise ValueError("Invalid app-server WebSocket frame")
            case _:
                pass

    async def _read_frame(self, socket: DaemonSocket) -> None:
        wire = await socket.recv()
        if not isinstance(wire, str):
            raise TypeError("Expected a JSON-RPC text frame from the daemon")
        await self._dispatch(classify(wire.encode()))

    async def _read(self, socket: DaemonSocket) -> None:
        try:
            while True:
                await self._read_frame(socket)
        except Exception as error:
            self._shutdown(f"Daemon stream ended ({type(error).__name__})")

    def _shutdown(self, reason: str) -> None:
        if self._failure is not None:
            return
        self._failure = reason
        for future in self._pending.values():
            if not future.done():
                future.set_exception(TransportClosedError(reason))
                _ = future.exception()
        if self._closed is not None:
            self._closed(reason)

    async def close(self) -> None:
        self._shutdown("Bridge closed its daemon connection")
        if self._reader is not None:
            _ = self._reader.cancel()
            with suppress(asyncio.CancelledError):
                await self._reader
            _ = await self._tasks.__aexit__(None, None, None)
            self._reader = None
        if self._connection is not None:
            await self._connection.socket.close()
