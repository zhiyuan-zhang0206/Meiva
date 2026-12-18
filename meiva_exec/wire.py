# meiva:note
# One end of an E7 or E8 socketpair on the running event loop: newline-framed `protocol` frames,
# and descriptors passed with SCM_RIGHTS (`socket.send_fds` / `socket.recv_fds`).
#
# A received descriptor waits in arrival order until the frame that carried it is decoded; only a
# `harness` frame carries one, so `receive` hands each `harness` frame the next descriptor. Every
# received descriptor is made non-inheritable, so no unit the Execution Host spawns holds an E8
# end. Sending is serialized, so frames from concurrent units never interleave.
# meiva:link meiva_exec/README.md

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
from collections import deque
from dataclasses import dataclass

from .protocol import MAX_FRAME_BYTES, Frame, FrameError, Harness, decode, encode

_RECEIVE_BYTES = 1 << 16
_MAX_FDS = 8


@dataclass(frozen=True)
class Received:
    frame: Frame
    fd: int | None = None


class FramedSocket:
    def __init__(self, sock: socket.socket) -> None:
        sock.setblocking(False)  # noqa: FBT003 - positional-only
        self.sock = sock
        self._buffer = bytearray()
        self._fds: deque[int] = deque()
        self._eof = False
        self._send_lock = asyncio.Lock()
        self._waiters: set[asyncio.Future[None]] = set()
        self.closed = False

    def fileno(self) -> int:
        return self.sock.fileno()

    async def _wait(self, *, write: bool) -> None:
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        fd = self.sock.fileno()

        def wake() -> None:
            if not ready.done():
                ready.set_result(None)

        (loop.add_writer if write else loop.add_reader)(fd, wake)
        self._waiters.add(ready)
        try:
            await ready
        finally:
            self._waiters.discard(ready)
            _ = (loop.remove_writer if write else loop.remove_reader)(fd)
        if self.closed:
            raise ConnectionResetError("the connection is closed")

    def _take_line(self) -> bytes | None:
        end = self._buffer.find(b"\n")
        if end < 0:
            if len(self._buffer) > MAX_FRAME_BYTES:
                raise FrameError(f"frame exceeds {MAX_FRAME_BYTES} bytes")
            return None
        line = bytes(self._buffer[:end])
        del self._buffer[: end + 1]
        return line

    # meiva:note
    # The next frame, or None once the peer closed its end. A malformed frame raises
    # `FrameError`; the caller drops the connection.
    async def receive(self) -> Received | None:
        while True:
            line = self._take_line()
            if line is not None:
                frame = decode(line)
                if isinstance(frame, Harness):
                    if not self._fds:
                        raise FrameError("harness frame arrived without its descriptor")
                    return Received(frame, self._fds.popleft())
                return Received(frame)
            if self._eof or self.closed:
                return None
            try:
                received = socket.recv_fds(self.sock, _RECEIVE_BYTES, _MAX_FDS)
                data, fds = received[0], received[1]
            except BlockingIOError:
                with contextlib.suppress(ConnectionResetError):
                    await self._wait(write=False)
                continue
            except OSError:
                data, fds = b"", []
            for fd in fds:
                os.set_inheritable(fd, False)  # noqa: FBT003 - positional-only
                self._fds.append(fd)
            if not data:
                self._eof = True
            self._buffer += data

    async def send(self, frame: Frame, *, fd: int | None = None) -> None:
        data = encode(frame)
        async with self._send_lock:
            if self.closed:
                raise ConnectionResetError("the connection is closed")
            if fd is not None:
                while True:
                    try:
                        sent = socket.send_fds(self.sock, [data], [fd])
                        break
                    except BlockingIOError:
                        await self._wait(write=True)
                data = data[sent:]
            if data:
                await asyncio.get_running_loop().sock_sendall(self.sock, data)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for waiter in self._waiters:
            if not waiter.done():
                _ = waiter.set_result(None)
        while self._fds:
            with contextlib.suppress(OSError):
                os.close(self._fds.popleft())
        self.sock.close()
