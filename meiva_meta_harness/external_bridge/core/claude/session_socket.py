"""Put one message into an open Claude Code session through the inbox socket it listens on."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from base.lm.harness.claude.peer import PeerMessage, peer_line

_CONNECT_S = 5.0
_CLOSE_S = 3.0


async def post_message(socket: Path, message: PeerMessage) -> None:
    """Write `message`; the session's transcript, not this call, says whether it was taken."""
    async with asyncio.timeout(_CONNECT_S):
        reader, writer = await asyncio.open_unix_connection(str(socket))
    try:
        writer.write(peer_line(message))
        writer.write_eof()
        await writer.drain()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_CLOSE_S):
                _ = await reader.read()
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
