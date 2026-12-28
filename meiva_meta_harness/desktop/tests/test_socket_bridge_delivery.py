# meiva:note
# What the stdio bridges do when the daemon behind the socket restarts, answers out of step, or
# either side writes text that UTF-8 cannot carry. Real sockets: what matters is what asyncio's
# transport does when the other end has gone.

from __future__ import annotations

import asyncio
import io
import json
import tempfile
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path

import pytest

from base.clock.tests.manual_timers import ManualTimers
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.desktop.browser import mcp_wrapper as browser_wrapper
from meiva_meta_harness.desktop.computer import mcp_wrapper as computer_wrapper
from meiva_meta_harness.desktop.mcp_socket_bridge import ReconnectingLink, serve_stdio

type Answer = Callable[[dict[str, object]], bytes]

_BOTH_SIDES = pytest.mark.parametrize("side", ["browser", "computer"])


def _object(line: bytes) -> dict[str, object]:
    decoded = object_of(json.loads, line)
    assert is_object_dict(decoded)
    return decoded


def _echo(request: dict[str, object]) -> bytes:
    return json.dumps({"id": request["id"], "ok": True, "result": request["tool"]}).encode() + b"\n"


class Daemon:
    """One generation of a daemon on `path`."""

    def __init__(self, path: Path, answer: Answer) -> None:
        self._path = path
        self._answer = answer
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self.tools: list[object] = []

    @property
    def connections(self) -> int:
        return len(self._writers)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        while line := await reader.readline():
            request = _object(line)
            self.tools.append(request["tool"])
            writer.write(self._answer(request))
            await writer.drain()

    async def __aenter__(self) -> Daemon:
        self._server = await asyncio.start_unix_server(self._serve, path=str(self._path))
        return self

    async def __aexit__(self, *_: object) -> None:
        assert self._server is not None
        self._server.close()
        for writer in self._writers:
            writer.close()
            await writer.wait_closed()
        self._path.unlink(missing_ok=True)


@pytest.fixture
def sock() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="meiva-bridge-", dir="/tmp") as directory:
        yield Path(directory) / "d.sock"


def _link(side: str, sock: Path) -> ReconnectingLink:
    timers = ManualTimers()
    if side == "browser":
        return browser_wrapper.ReconnectingSocketLink(
            socket_path=sock, timeout_reader=lambda: 10.0, asleep=timers.asleep
        )
    return computer_wrapper.ReconnectingSocketLink(
        sock=str(sock), agent_id=None, timeout_reader=lambda: 10.0, asleep=timers.asleep
    )


def _call(tool: str) -> dict[str, object]:
    return {"method": "call_tool", "tool": tool, "args": {}}


@_BOTH_SIDES
async def test_a_call_after_the_daemon_restarted_reaches_the_new_one_once(
    side: str, sock: Path
) -> None:
    link = _link(side, sock)
    async with Daemon(sock, _echo) as old:
        assert await link.request(_call("before")) == "before"
    async with Daemon(sock, _echo) as new:
        assert await link.request(_call("after")) == "after"
        assert (old.tools, new.tools) == (["before"], ["after"])
        link.close()


@_BOTH_SIDES
async def test_a_request_that_left_in_part_is_not_sent_again(side: str, sock: Path) -> None:
    connections = 0

    async def take_a_byte_and_go(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal connections
        connections += 1
        _ = await reader.readexactly(1)
        writer.transport.abort()

    server = await asyncio.start_unix_server(take_a_byte_and_go, path=str(sock))
    link = _link(side, sock)
    try:
        with pytest.raises(OSError):
            # Far more than a socket buffer holds, so the first send takes only a part.
            _ = await link.request(_call("x" * 32 * 1024 * 1024))
        assert connections == 1
    finally:
        link.close()
        server.close()


@_BOTH_SIDES
@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(b'{"id": 77, "ok": true, "result": "stray"}\n', id="another request's id"),
        pytest.param(b"not json\n", id="not JSON"),
        pytest.param(b"[]\n", id="not an object"),
    ],
)
async def test_a_frame_that_is_not_the_answer_fails_one_call_and_not_the_next(
    side: str, frame: bytes, sock: Path
) -> None:
    def answer(request: dict[str, object]) -> bytes:
        return (frame if request["tool"] == "first" else b"") + _echo(request)

    link = _link(side, sock)
    async with Daemon(sock, answer) as daemon:
        with pytest.raises((RuntimeError, ValueError)):
            _ = await link.request(_call("first"))
        assert await link.request(_call("second")) == "second"
        assert await link.request(_call("third")) == "third"
        # The daemon may have carried the first call out, so it is not sent again.
        assert daemon.tools == ["first", "second", "third"]
        link.close()


@_BOTH_SIDES
async def test_a_cancelled_call_does_not_leave_its_answer_to_the_next(
    side: str, sock: Path
) -> None:
    tools: list[object] = []
    received, answer_late, hung_up = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with suppress(ConnectionError):
            while line := await reader.readline():
                request = _object(line)
                tools.append(request["tool"])
                if request["tool"] == "first":
                    received.set()
                    _ = await answer_late.wait()
                writer.write(_echo(request))
        hung_up.set()
        writer.close()

    server = await asyncio.start_unix_server(serve, path=str(sock))
    link = _link(side, sock)
    try:
        first = asyncio.create_task(link.request(_call("first")))
        _ = await received.wait()
        _ = first.cancel()
        with pytest.raises(asyncio.CancelledError):
            _ = await first
        answer_late.set()
        async with asyncio.timeout(5.0):
            _ = await hung_up.wait()
        assert await link.request(_call("second")) == "second"
        assert tools == ["first", "second"]
    finally:
        link.close()
        server.close()


async def _serve_lines(link: ReconnectingLink, *lines: bytes) -> list[dict[str, object]]:
    stdout = io.BytesIO()
    await serve_stdio("chrome", link, stdin=io.BytesIO(b"\n".join(lines) + b"\n"), stdout=stdout)
    return [_object(line) for line in stdout.getvalue().splitlines()]


_PING = b'{"jsonrpc": "2.0", "id": 2, "method": "ping"}'
_PONG: dict[str, object] = {"jsonrpc": "2.0", "id": 2, "result": {}}
_TOOL_CALL = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "t"}}'


@pytest.mark.parametrize(
    ("request_line", "daemon_line", "expected"),
    [
        pytest.param(
            _TOOL_CALL,
            rb'{"id": 1, "ok": true, "result": {"content": [{"type": "text", "text": "a\ud83d"}]}}',
            {"id": 1, "result": {"content": [{"type": "text", "text": "a?"}]}},
            id="tool result",
        ),
        pytest.param(
            _TOOL_CALL,
            rb'{"id": 1, "ok": false, "error": "a\ud83d"}',
            {"id": 1, "error": {"code": -32603, "message": "a?"}},
            id="tool error",
        ),
        pytest.param(
            rb'{"jsonrpc": "2.0", "id": 1, "method": "a\ud83d"}',
            b"",
            {"id": 1, "error": {"code": -32601, "message": "Method not found: a?"}},
            id="method",
        ),
        pytest.param(
            rb'{"jsonrpc": "2.0", "id": "a\ud83d", "method": "ping"}',
            b"",
            {"id": "a?", "result": {}},
            id="request id",
        ),
    ],
)
async def test_half_an_emoji_in_a_reply_does_not_end_the_bridge(
    request_line: bytes, daemon_line: bytes, expected: dict[str, object], sock: Path
) -> None:
    async with Daemon(sock, lambda _request: daemon_line + b"\n"):
        replies = await _serve_lines(_link("browser", sock), request_line, _PING)
    assert replies == [{"jsonrpc": "2.0", **expected}, _PONG]


async def test_half_an_emoji_in_the_arguments_fails_that_call_alone(sock: Path) -> None:
    refused = (
        rb'{"jsonrpc": "2.0", "id": 1, "method": "tools/call",'
        rb' "params": {"name": "t", "arguments": {"text": "private words \ud83d"}}}'
    )
    link = _link("browser", sock)
    async with Daemon(sock, _echo) as daemon:
        assert await link.request(_call("before")) == "before"
        [reply, pong] = await _serve_lines(link, refused, _PING)
        assert daemon.tools == ["before"]
    error = reply["error"]
    assert reply["id"] == 1
    assert is_object_dict(error)
    assert "surrogates not allowed" in str(error["message"])
    assert "private words" not in str(error["message"])
    assert pong == _PONG


async def test_a_request_that_cannot_be_encoded_keeps_the_browser_link(sock: Path) -> None:
    link = _link("browser", sock)
    async with Daemon(sock, _echo) as daemon:
        assert await link.request(_call("before")) == "before"
        with pytest.raises(UnicodeEncodeError):
            _ = await link.request(_call("\ud83d"))
        assert await link.request(_call("after")) == "after"
        assert daemon.connections == 1
        link.close()
