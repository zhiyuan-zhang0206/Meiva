"""Put one message into an open Claude Code session through the inbox socket it listens on."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from base.lm.harness.claude.peer import PeerMessage, peer_line

_CONNECT_S = 5.0
_WRITE_S = 5.0
_CLOSE_S = 3.0


async def post_message(socket: Path, message: PeerMessage, *, write_s: float = _WRITE_S) -> None:
    """Write `message`; the session's transcript, not this call, says whether it was taken.

    A suspended process still accepts the connection but reads nothing, so what the kernel does
    not take within `write_s` is dropped with a `TimeoutError`.
    """
    async with asyncio.timeout(_CONNECT_S):
        reader, writer = await asyncio.open_unix_connection(str(socket))
    # `drain` then waits until the kernel has all of it.
    writer.transport.set_write_buffer_limits(0)
    try:
        writer.write(peer_line(message))
        async with asyncio.timeout(write_s):
            await writer.drain()
        writer.write_eof()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_CLOSE_S):
                _ = await reader.read()
    finally:
        # `close` would wait for the unsent rest without a limit.
        writer.transport.abort()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
