"""What the ChatGPT app runs in place of its own Codex executable so that the Bridge can join it.

The app talks to its App Server over a private pipe, which nothing else can reach. This program
starts that same App Server on a Unix socket and carries the app's messages to it, so the machine's
Bridge connects to the server that has the user's sessions open. Any other Codex command runs
unchanged.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

import psutil
from websockets.asyncio.client import ClientConnection, unix_connect
from websockets.asyncio.connection import Connection
from websockets.exceptions import ConnectionClosed

_MAX_LINE_BYTES = 256 * 1024 * 1024
_FRAME_CHARS = 4 * 1024 * 1024
_START_SECONDS = 15
_STOP_SECONDS = 5
# With one of these, `codex app-server` is a single answer, a helper, or has its own transport.
_OTHER_USES = ("--listen", "--stdio", "--startup-", "--print-startup-config", "--help", "-h")
_SUBCOMMANDS = frozenset({"daemon", "proxy", "generate-ts", "generate-json-schema", "help"})


def serves_the_app(arguments: Sequence[str]) -> bool:
    """Whether these Codex arguments start the App Server the app keeps on its pipe."""
    if "app-server" not in arguments:
        return False
    rest = arguments[arguments.index("app-server") + 1 :]
    return not any(word in _SUBCOMMANDS or word.startswith(_OTHER_USES) for word in rest)


async def _connect(path: Path, server: psutil.Process) -> ClientConnection:
    async with asyncio.timeout(_START_SECONDS):
        while True:
            try:
                return await unix_connect(str(path), compression=None, max_size=None)
            except OSError:
                if not server.is_running():
                    raise
                await asyncio.sleep(0.05)


async def _to_server(lines: asyncio.StreamReader, connection: Connection) -> None:
    with suppress(ConnectionClosed):
        while line := await lines.readline():
            text = line.decode()
            # The App Server refuses a single WebSocket frame over 16 MiB; pasted images exceed it.
            await connection.send(
                [text[at : at + _FRAME_CHARS] for at in range(0, len(text), _FRAME_CHARS)]
            )


def _write(message: str | bytes) -> None:
    data = message.encode() if isinstance(message, str) else message
    _ = sys.stdout.buffer.write(data + b"\n")
    _ = sys.stdout.buffer.flush()


async def _to_app(connection: Connection, lines: asyncio.StreamReader) -> None:
    with suppress(ConnectionClosed):
        async for message in connection:
            await asyncio.to_thread(_write, message)
    lines.feed_eof()


async def _carry(path: Path, server: psutil.Process) -> None:
    """Carry messages both ways until the app or the App Server ends the conversation."""
    lines = asyncio.StreamReader(limit=_MAX_LINE_BYTES)
    _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(lines), sys.stdin
    )
    async with await _connect(path, server) as connection, asyncio.TaskGroup() as tasks:
        answers = tasks.create_task(_to_app(connection, lines))
        await _to_server(lines, connection)
        _ = answers.cancel()


def _stop(server: psutil.Process) -> None:
    """End the App Server with its app, as its closed pipe would have done."""
    try:
        server.terminate()
        _ = server.wait(_STOP_SECONDS)
    except psutil.TimeoutExpired:
        # A running turn holds a graceful stop open.
        server.kill()
    except psutil.NoSuchProcess:
        return


def main(argv: Sequence[str]) -> None:
    sockets, codex, *arguments = argv
    if not serves_the_app(arguments):
        os.execv(codex, [codex, *arguments])  # noqa: S606 - the app's own Codex, its own arguments
    path = Path(sockets) / f"{os.getpid()}.sock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    server = psutil.Process()
    if os.fork() == 0:
        try:
            asyncio.run(_carry(path, server))
        finally:
            _stop(server)
            path.unlink(missing_ok=True)
        return
    # The process the app started becomes the App Server, so the app supervises the real one.
    nothing = os.open(os.devnull, os.O_RDWR)
    _ = os.dup2(nothing, 0)
    _ = os.dup2(nothing, 1)
    os.execv(codex, [codex, *arguments, "--listen", f"unix://{path}"])  # noqa: S606 - as above


if __name__ == "__main__":
    main(sys.argv[1:])
