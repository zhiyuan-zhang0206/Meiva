# meiva:note
# Unit tests for the chrome MCP bridge's socket link: both Link (request/response
# framing) and ReconnectingSocketLink (automatic reconnect on transport errors).

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest

from base.clock.tests.manual_timers import ManualTimers
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of
from meiva_meta_harness.desktop import mcp_socket_bridge
from meiva_meta_harness.desktop.browser import mcp_wrapper as browser_wrapper
from meiva_meta_harness.desktop.browser.mcp_wrapper import Link, ReconnectingSocketLink
from meiva_meta_harness.desktop.computer import mcp_wrapper as computer_wrapper
from meiva_meta_harness.desktop.mcp_socket_bridge import ReconnectingLink, SocketLink

if TYPE_CHECKING:
    from meiva_meta_harness.desktop.computer.mcp_daemon import ComputerMcpDaemon


# meiva:note
# Both links are told their socket; the computer link also stamps an identity.
def _make_reconnecting(
    side: str, timers: ManualTimers, *, timeout_reader: Callable[[], float]
) -> ReconnectingLink:
    if side == "browser":
        return browser_wrapper.ReconnectingSocketLink(
            socket_path=Path("/unused.sock"),
            asleep=timers.asleep,
            timeout_reader=timeout_reader,
        )
    return computer_wrapper.ReconnectingSocketLink(
        sock="/unused.sock",
        agent_id=None,
        asleep=timers.asleep,
        timeout_reader=timeout_reader,
    )


# meiva:note
# The computer link carries the agent identity it stamps on every request.
def _make_link(
    side: str,
    reader: FakeReader,
    writer: FakeWriter,
    *,
    timeout_reader: Callable[[], float],
) -> SocketLink:
    stream_reader = cast(asyncio.StreamReader, reader)
    stream_writer = cast(asyncio.StreamWriter, writer)
    if side == "browser":
        return browser_wrapper.Link(stream_reader, stream_writer, timeout_reader=timeout_reader)
    return computer_wrapper.Link(
        stream_reader, stream_writer, timeout_reader=timeout_reader, agent_id=None
    )


# ---------------------------------------------------------------------------
# Fake stream helpers
# ---------------------------------------------------------------------------


class FakeWriter:
    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.closed = False

    def write(self, b: bytes) -> None:
        self.written.append(b)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed


class FakeReader:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""


def _line(obj: dict[str, object]) -> bytes:
    return (json.dumps(obj) + "\n").encode()


def _ok_link(result: object = "ok") -> Link:
    """Return a Link whose first request returns *result*."""
    reader = FakeReader([_line({"id": 1, "ok": True, "result": result})])
    return Link(reader, FakeWriter(), timeout_reader=lambda: 1.0)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Link tests
# ---------------------------------------------------------------------------


async def test_request_raises_on_error_response() -> None:
    reader = FakeReader([_line({"id": 1, "ok": False, "error": "boom"})])
    link = Link(reader, FakeWriter(), timeout_reader=lambda: 1.0)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="boom"):
        await link.request({"method": "call_tool", "tool": "x", "args": {}})


async def test_request_raises_on_closed_connection() -> None:
    link = Link(FakeReader([]), FakeWriter(), timeout_reader=lambda: 1.0)  # type: ignore[arg-type]
    with pytest.raises(ConnectionError, match="closed"):
        await link.request({"method": "list_tools"})


async def test_request_raises_on_id_mismatch() -> None:
    """A response carrying the wrong id (stream desync) fails loud, never returns
    another call's result."""
    reader = FakeReader([_line({"id": 99, "ok": True, "result": "wrong"})])
    link = Link(reader, FakeWriter(), timeout_reader=lambda: 1.0)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="!= request"):
        await link.request({"method": "list_tools"})


class HangingReader(FakeReader):
    """A reader whose readline never returns — simulates a wedged daemon."""

    async def readline(self) -> bytes:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


async def test_reconnecting_link_surfaces_timeout_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression (audit round 2, P1): a request that timed out after being
    written may have been EXECUTED by the daemon (response lost in transit);
    retrying a browser write would double-execute it. The wrapper must
    surface the timeout and close the dead link (so the NEXT call
    reconnects), not retry."""
    connect_calls = 0

    async def _fake_connect():
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            return Link(HangingReader([]), FakeWriter(), timeout_reader=lambda: 0.01)  # type: ignore[arg-type]
        return _ok_link("recovered")

    reconnecting = ReconnectingSocketLink(
        socket_path=Path("/unused.sock"), max_retries=2, base_delay=0.0, timeout_reader=lambda: 0.01
    )
    reconnecting._connect_once = _fake_connect  # type: ignore[assignment]

    with pytest.raises(TimeoutError):
        await reconnecting.request({"method": "call_tool", "tool": "x", "args": {}})
    assert connect_calls == 1, "a may-have-executed timeout must not be retried"

    # the dead link is closed: the next request reconnects and succeeds
    result = await reconnecting.request({"method": "list_tools"})
    assert result == "recovered"
    assert connect_calls == 2


# meiva:note
# The ReconnectingSocketLink cases below: reconnect on transport errors.


async def test_reconnecting_link_serializes_requests() -> None:
    """Concurrent requests are serialized; reconnect doesn't race."""
    results = []

    reader = FakeReader(
        [
            _line({"id": 1, "ok": True, "result": "first"}),
            _line({"id": 2, "ok": True, "result": "second"}),
        ]
    )

    async def _fake_connect():
        return Link(reader, FakeWriter(), timeout_reader=lambda: 1.0)  # type: ignore[arg-type]

    link = ReconnectingSocketLink(
        socket_path=Path("/unused.sock"), max_retries=1, base_delay=0.0, timeout_reader=lambda: 1.0
    )
    link._connect_once = _fake_connect  # type: ignore[assignment]

    async def req(payload: dict[str, object]) -> None:
        r = await link.request(payload)  # pyright: ignore[reportUnknownArgumentType]
        results.append(r)  # pyright: ignore[reportUnknownMemberType]

    await asyncio.gather(
        req({"method": "first"}),
        req({"method": "second"}),
    )
    assert results == ["first", "second"]


async def test_reconnecting_link_does_not_retry_after_delivery_loss() -> None:
    """Regression (audit round 2, P1): a transport error raised AFTER the
    payload was written (connection reset mid-round-trip) means the daemon
    may have executed the call — the wrapper must surface, not retry."""
    connect_calls = 0

    async def _fake_connect():
        nonlocal connect_calls
        connect_calls += 1
        link_ = _ok_link("unused")

        async def reset_request(payload: dict[str, object]) -> object:
            raise ConnectionResetError("daemon died mid-round-trip")

        link_.request = reset_request  # type: ignore[assignment]
        return link_

    reconnecting = ReconnectingSocketLink(
        socket_path=Path("/unused.sock"), max_retries=3, base_delay=0.0, timeout_reader=lambda: 1.0
    )
    reconnecting._connect_once = _fake_connect  # type: ignore[assignment]

    with pytest.raises(ConnectionResetError):
        await reconnecting.request({"method": "call_tool", "tool": "x", "args": {}})
    assert connect_calls == 1, "a may-have-executed reset must not be retried"


async def test_shared_socket_bridge_dials_with_bounded_retries() -> None:
    import socket
    import tempfile

    timers = ManualTimers()
    bridge = mcp_socket_bridge
    with tempfile.TemporaryDirectory(prefix="meiva-bridge-", dir="/tmp") as directory:
        root = Path(directory)
        refused_sock = root / "refused.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(refused_sock))
        with pytest.raises(ConnectionError) as error:
            await bridge.dial_unix_socket(
                str(refused_sock), service_label="chrome MCP daemon", asleep=timers.asleep
            )
        assert f"chrome MCP daemon not reachable at {refused_sock}:" in str(error.value)
        assert error.value.__context__ is None
        assert timers.sleeps == [0.5] * 9

        live_sock = root / "live.sock"

        async def _accept(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(b"x" * 100_000 + b"\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_unix_server(_accept, path=str(live_sock))
        try:
            reader, writer = await bridge.dial_unix_socket(
                str(live_sock), service_label="chrome MCP daemon", asleep=timers.asleep
            )
            try:
                assert len(await reader.readline()) == 100_001
            finally:
                writer.close()
        finally:
            server.close()
            await server.wait_closed()


@pytest.mark.parametrize("side", ["browser", "computer"])
async def test_wrapper_retry_budget_and_backoff(side: str) -> None:
    timers = ManualTimers()
    reconnecting = _make_reconnecting(side, timers, timeout_reader=lambda: 1.0)
    failure = RuntimeError("offline")
    connect = AsyncMock(side_effect=failure)
    reconnecting._connect_once = connect
    with pytest.raises(RuntimeError, match="offline") as error:
        await reconnecting.request({"method": "list_tools"})
    assert error.value is failure
    assert connect.await_count == 6
    base = 1.0 if side == "browser" else 0.5
    assert timers.sleeps == [base * 2**attempt for attempt in range(5)]


@pytest.mark.parametrize("side", ["browser", "computer"])
async def test_wrapper_failure_policy_and_wire_messages(side: str) -> None:
    timers = ManualTimers()
    label = "chrome MCP daemon" if side == "browser" else "computer MCP daemon"
    cases = [
        (b"", ConnectionError, f"{label} closed the connection", True),
        (
            _line({"id": 9, "ok": True, "result": None}),
            RuntimeError,
            f"{label} response id 9 != request 1",
            side == "computer",
        ),
        (
            _line({"id": 1, "ok": False, "error": "daemon refused"}),
            RuntimeError,
            "daemon refused",
            side == "computer",
        ),
        (_line({"id": 1, "ok": False}), RuntimeError, f"{label} error", side == "computer"),
    ]
    for line, error_type, message, should_close in cases:
        writer = FakeWriter()
        closed: list[bool] = []
        writer.close = lambda closed=closed: closed.append(True)
        reconnecting = _make_reconnecting(side, timers, timeout_reader=lambda: 1.0)
        connect = AsyncMock(
            return_value=_make_link(side, FakeReader([line]), writer, timeout_reader=lambda: 1.0)
        )
        reconnecting._connect_once = connect
        with pytest.raises(error_type) as error:
            await reconnecting.request({"method": "call_tool", "tool": "x", "args": {}})
        assert str(error.value) == message
        assert connect.await_count == 1
        assert len(writer.written) == 1
        assert bool(closed) is should_close
        assert (reconnecting._link is None) is should_close


@pytest.mark.parametrize("side", ["browser", "computer"])
async def test_upstream_rejection_is_browser_only(side: str) -> None:
    timers = ManualTimers()
    rejection = "chrome upstream session is down; restart browser-mcp before continuing"
    writers = [FakeWriter(), FakeWriter()]
    closed: list[int] = []
    for index, writer in enumerate(writers):
        writer.close = lambda index=index: closed.append(index)
    links = [
        _make_link(
            side,
            FakeReader([_line({"id": 1, "ok": False, "error": rejection})]),
            writers[0],
            timeout_reader=lambda: 1.0,
        ),
        _make_link(
            side,
            FakeReader([_line({"id": 1, "ok": True, "result": "ok"})]),
            writers[1],
            timeout_reader=lambda: 1.0,
        ),
    ]
    connect = AsyncMock(side_effect=links)
    reconnecting = _make_reconnecting(side, timers, timeout_reader=lambda: 1.0)
    reconnecting._connect_once = connect
    if side == "browser":
        assert await reconnecting.request({"method": "call_tool", "tool": "x"}) == "ok"
        assert connect.await_count == 2
        assert [len(writer.written) for writer in writers] == [1, 1]
        assert timers.sleeps == [1.0]
    else:
        with pytest.raises(RuntimeError, match=rejection):
            await reconnecting.request({"method": "call_tool", "tool": "x"})
        assert connect.await_count == 1
        assert [len(writer.written) for writer in writers] == [1, 0]
        assert timers.sleeps == []
    assert closed == [0]


@pytest.mark.parametrize("side", ["browser", "computer"])
async def test_stalled_drain_is_unknown_delivery_without_retry(
    monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    timers = ManualTimers()

    class StalledWriter(FakeWriter):
        def __init__(self) -> None:
            super().__init__()
            self.closed = False

        async def drain(self) -> None:
            await asyncio.Event().wait()

        def close(self) -> None:
            self.closed = True

    writer = StalledWriter()
    connect = AsyncMock(
        return_value=_make_link(side, FakeReader([]), writer, timeout_reader=lambda: 0.01)
    )
    reconnecting = _make_reconnecting(side, timers, timeout_reader=lambda: 0.01)
    reconnecting._connect_once = connect
    with pytest.raises(TimeoutError):
        await reconnecting.request({"method": "call_tool", "tool": "x"})
    assert connect.await_count == 1
    assert len(writer.written) == 1
    assert writer.closed


@pytest.mark.parametrize("side", ["browser", "computer"])
@pytest.mark.parametrize("fail_stage", ["write", "drain"])
async def test_write_or_drain_failure_is_not_retried(side: str, fail_stage: str) -> None:
    timers = ManualTimers()

    class FailingWriter(FakeWriter):
        def write(self, b: bytes) -> None:
            if fail_stage == "write":
                raise BrokenPipeError("socket broke")
            super().write(b)

        async def drain(self) -> None:
            if fail_stage == "drain":
                raise BrokenPipeError("socket broke")

    failed_writer = FailingWriter()
    success_writer = FakeWriter()
    closed: list[bool] = []
    failed_writer.close = lambda: closed.append(True)
    connect = AsyncMock(
        side_effect=[
            _make_link(side, FakeReader([]), failed_writer, timeout_reader=lambda: 1.0),
            _make_link(
                side,
                FakeReader([_line({"id": 1, "ok": True, "result": "ok"})]),
                success_writer,
                timeout_reader=lambda: 1.0,
            ),
        ]
    )
    reconnecting = _make_reconnecting(side, timers, timeout_reader=lambda: 1.0)
    reconnecting._connect_once = connect
    with pytest.raises(BrokenPipeError, match="socket broke"):
        await reconnecting.request({"method": "call_tool", "tool": "x"})
    assert connect.await_count == 1
    assert [len(failed_writer.written), len(success_writer.written)] == [
        0 if fail_stage == "write" else 1,
        0,
    ]
    assert closed == [True]
    assert timers.sleeps == []


@pytest.mark.parametrize("side", ["browser", "computer"])
async def test_closed_before_write_retries_without_sending(side: str) -> None:
    timers = ManualTimers()
    closed = FakeWriter()
    closed.close()
    fresh = FakeWriter()
    connect = AsyncMock(
        side_effect=[
            _make_link(side, FakeReader([]), closed, timeout_reader=lambda: 1.0),
            _make_link(
                side,
                FakeReader([_line({"id": 1, "ok": True, "result": "ok"})]),
                fresh,
                timeout_reader=lambda: 1.0,
            ),
        ]
    )
    reconnecting = _make_reconnecting(side, timers, timeout_reader=lambda: 1.0)
    reconnecting._connect_once = connect
    assert await reconnecting.request({"method": "call_tool", "tool": "click"}) == "ok"
    assert connect.await_count == 2
    assert [len(closed.written), len(fresh.written)] == [0, 1]
    assert timers.sleeps == [1.0 if side == "browser" else 0.5]


async def _run_stdio(
    messages: list[str], replies: list[bytes]
) -> tuple[list[dict[str, object]], FakeWriter]:
    import io

    link = ReconnectingSocketLink(
        socket_path=Path("/unused.sock"), max_retries=0, base_delay=0.0, timeout_reader=lambda: 1.0
    )
    writer = FakeWriter()
    link._connect_once = AsyncMock(  # type: ignore[assignment]
        return_value=Link(FakeReader(replies), writer, timeout_reader=lambda: 1.0)  # type: ignore[arg-type]
    )
    stdin = io.BytesIO(("\n".join(messages) + "\n").encode("utf-8"))
    stdout = io.BytesIO()
    await mcp_socket_bridge.serve_stdio("chrome", link, stdin=stdin, stdout=stdout)
    responses: list[dict[str, object]] = []
    for line in stdout.getvalue().decode("utf-8").splitlines():
        item = object_of(json.loads, line)
        assert is_object_dict(item)
        responses.append(item)
    return responses, writer


async def test_stdio_jsonrpc_handshake_and_notifications() -> None:
    messages = [
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "2099-01-01"},
            }
        ),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
    ]
    responses, _ = await _run_stdio(messages, [])
    assert [r["id"] for r in responses] == [1, 2, 3]
    first_result = responses[0]["result"]
    second_result = responses[1]["result"]
    assert is_object_dict(first_result)
    assert is_object_dict(second_result)
    assert first_result["protocolVersion"] == "2025-06-18"
    assert first_result["capabilities"] == {"tools": {"listChanged": False}}
    assert first_result["serverInfo"] == {"name": "chrome", "version": "1.0.0"}
    assert second_result["protocolVersion"] == "2025-11-25"
    assert responses[2] == {"jsonrpc": "2.0", "id": 3, "result": {}}


async def test_stdio_jsonrpc_tools_and_error_passthrough() -> None:
    replies = [
        _line(
            {
                "id": 1,
                "ok": True,
                "result": [{"name": "click", "description": "Click", "inputSchema": {}}],
            }
        ),
        _line(
            {
                "id": 2,
                "ok": True,
                "result": {"content": [{"type": "text", "text": "clicked"}], "isError": False},
            }
        ),
        _line(
            {
                "id": 3,
                "ok": True,
                "result": {"content": [{"type": "text", "text": "bad arg"}], "isError": True},
            }
        ),
        _line({"id": 4, "ok": False, "error": "chrome daemon refused"}),
    ]
    messages = [
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "click", "arguments": {"x": 10}},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "click", "arguments": {"x": -1}},
            }
        ),
        json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "boom"}}),
        json.dumps(
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"arguments": {}}}
        ),
        json.dumps({"jsonrpc": "2.0", "id": 9, "method": "unknown/method"}),
        "{not json",
        json.dumps([1, 2, 3]),
    ]
    responses, writer = await _run_stdio(messages, replies)
    assert writer.closed
    expected_tools: list[dict[str, object]] = [
        {"name": "click", "description": "Click", "inputSchema": {}}
    ]
    assert responses[0]["result"] == {"tools": expected_tools}
    assert responses[1]["result"] == {
        "content": [{"type": "text", "text": "clicked"}],
        "isError": False,
    }
    assert responses[2]["result"] == {
        "content": [{"type": "text", "text": "bad arg"}],
        "isError": True,
    }
    assert responses[3]["error"] == {"code": -32603, "message": "chrome daemon refused"}
    error_codes: list[object] = []
    for r in responses[4:]:
        err = r["error"]
        assert is_object_dict(err)
        error_codes.append(err["code"])
    assert error_codes == [-32602, -32601, -32700, -32600]

    sent: list[dict[str, object]] = []
    for raw in writer.written:
        decoded = object_of(json.loads, raw)
        assert is_object_dict(decoded)
        sent.append(decoded)
    assert (sent[1]["tool"], sent[1]["args"]) == ("click", {"x": 10})
    assert (sent[3]["tool"], sent[3]["args"]) == ("boom", {})


async def test_stdio_reconnects_after_not_delivered_and_handles_disconnect() -> None:
    import io

    connect_calls = 0

    async def _connect():
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            dead = FakeWriter()
            dead.close()
            return Link(FakeReader([]), dead, timeout_reader=lambda: 1.0)  # type: ignore[arg-type]
        return _ok_link([{"name": "ping_tool"}])

    link = ReconnectingSocketLink(
        socket_path=Path("/unused.sock"), max_retries=2, base_delay=0.0, timeout_reader=lambda: 1.0
    )
    link._connect_once = _connect  # type: ignore[assignment]
    stdin = io.BytesIO(
        (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n").encode()
    )
    stdout = io.BytesIO()
    await mcp_socket_bridge.serve_stdio("chrome", link, stdin=stdin, stdout=stdout)
    resp = object_of(json.loads, stdout.getvalue().decode("utf-8"))
    assert is_object_dict(resp)
    assert resp["result"] == {"tools": [{"name": "ping_tool", "inputSchema": {"type": "object"}}]}
    assert connect_calls == 2


_FORBIDDEN_WIRE_KEYS = frozenset(
    {"input_schema", "output_schema", "is_error", "structured_content", "mime_type"}
)


def _find_keys(value: object, forbidden: frozenset[str], path: str = "$") -> list[str]:
    from base.host.boundary.json_values import is_object_dict, is_object_list

    found: list[str] = []
    if is_object_dict(value):
        for key, item in value.items():
            child_path = f"{path}.{key}"
            if key in forbidden:
                found.append(child_path)
            found.extend(_find_keys(item, forbidden, child_path))
    elif is_object_list(value):
        for index, item in enumerate(value):
            found.extend(_find_keys(item, forbidden, f"{path}[{index}]"))
    return found


def _reconnecting_link_with_replies(replies: list[bytes]) -> ReconnectingSocketLink:
    reader = cast(asyncio.StreamReader, FakeReader(replies))
    writer = cast(asyncio.StreamWriter, FakeWriter())
    link = ReconnectingSocketLink(
        socket_path=Path("/unused.sock"), max_retries=0, base_delay=0.0, timeout_reader=lambda: 1.0
    )
    link._connect_once = AsyncMock(  # type: ignore[assignment]
        return_value=Link(reader, writer, timeout_reader=lambda: 1.0)
    )
    return link


async def _bridge_call(
    link: ReconnectingSocketLink, payload: dict[str, object]
) -> dict[str, object]:
    resp = await mcp_socket_bridge.handle_jsonrpc_line(
        json.dumps(payload).encode(),
        server_name="computer_use",
        link=link,
    )
    assert resp is not None
    assert _find_keys(resp, _FORBIDDEN_WIRE_KEYS) == []
    return resp


def _real_computer_daemon(home: Path) -> ComputerMcpDaemon:
    from base.clock.tests.fakes import system_clock
    from meiva_meta_harness.desktop.computer.mcp_daemon import ComputerMcpDaemon
    from meiva_meta_harness.desktop.computer.tests.slices import (
        FakeDesktopHelper,
        computer_use_config,
    )

    return ComputerMcpDaemon(
        computer_use_config(),
        sock="/nonexistent-test.sock",
        helper=FakeDesktopHelper(),
        clock=system_clock(),
        home=home,
        swiftc=None,
    )


async def test_bridge_normalizes_real_computer_daemon_tools_list(tmp_path: Path) -> None:
    from mcp import types as mcp_types

    from base.host.boundary.json_values import is_object_dict, is_object_list
    from meiva_meta_harness.desktop.computer.execute import TOOLS

    daemon = _real_computer_daemon(tmp_path)
    list_reply = await daemon._dispatch({"id": 1, "method": "list_tools"})
    assert list_reply["ok"] is True

    link = _reconnecting_link_with_replies(
        [_line({"id": 1, "ok": True, "result": list_reply["result"]})]
    )
    list_resp = await _bridge_call(link, {"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    validated_list = mcp_types.ListToolsResult.model_validate(list_resp["result"])
    assert [tool.name for tool in validated_list.tools] == [tool["name"] for tool in TOOLS]
    raw_result = list_resp["result"]
    assert is_object_dict(raw_result)
    raw_tools = raw_result["tools"]
    assert is_object_list(raw_tools)
    for raw_tool, declared in zip(raw_tools, TOOLS, strict=True):
        assert is_object_dict(raw_tool)
        assert raw_tool["inputSchema"] == declared["input_schema"]


@pytest.mark.parametrize("tool_name", ["frontmost_app", "snapshot"])
async def test_bridge_normalizes_real_computer_daemon_call_tool(
    tmp_path: Path, tool_name: str
) -> None:
    from mcp import types as mcp_types

    daemon = _real_computer_daemon(tmp_path)
    reply = await daemon._dispatch({"id": 1, "method": "call_tool", "tool": tool_name, "args": {}})
    assert reply["ok"] is True

    link = _reconnecting_link_with_replies(
        [_line({"id": 1, "ok": True, "result": reply["result"]})]
    )
    call_resp = await _bridge_call(
        link,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": {}},
        },
    )
    validated_call = mcp_types.CallToolResult.model_validate(call_resp["result"])
    assert validated_call.is_error is False
    assert len(validated_call.content) == 1


async def test_bridge_normalizes_tool_aliases() -> None:
    from mcp import types as mcp_types

    link = _reconnecting_link_with_replies(
        [
            _line(
                {
                    "id": 1,
                    "ok": True,
                    "result": [
                        {
                            "name": "legacy_snake",
                            "input_schema": {"type": "object", "properties": {"x": {}}},
                            "output_schema": {"type": "object"},
                        },
                        {
                            "name": "camel_wins",
                            "inputSchema": {"type": "object", "title": "keep"},
                            "input_schema": {"type": "object", "title": "drop"},
                            "outputSchema": {"type": "object", "title": "keep-out"},
                            "output_schema": {"type": "object", "title": "drop-out"},
                        },
                        {"name": "missing_schema"},
                    ],
                }
            )
        ]
    )
    list_resp = await _bridge_call(link, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    parsed = mcp_types.ListToolsResult.model_validate(list_resp["result"])
    assert [t.name for t in parsed.tools] == ["legacy_snake", "camel_wins", "missing_schema"]
    assert parsed.tools[0].input_schema == {"type": "object", "properties": {"x": {}}}
    assert parsed.tools[0].output_schema == {"type": "object"}
    assert parsed.tools[1].input_schema == {"type": "object", "title": "keep"}
    assert parsed.tools[1].output_schema == {"type": "object", "title": "keep-out"}
    assert parsed.tools[2].input_schema == {"type": "object"}


async def test_bridge_normalizes_call_result_aliases() -> None:
    from mcp import types as mcp_types

    link = _reconnecting_link_with_replies(
        [
            _line(
                {
                    "id": 1,
                    "ok": True,
                    "result": {
                        "content": [
                            {"type": "image", "data": "aGVsbG8=", "mime_type": "image/png"},
                            {
                                "type": "image",
                                "data": "aGVsbG8=",
                                "mimeType": "image/jpeg",
                                "mime_type": "image/png",
                            },
                            {"type": "audio", "data": "aGVsbG8=", "mime_type": "audio/wav"},
                            {
                                "type": "resource",
                                "resource": {
                                    "uri": "file:///tmp/x.txt",
                                    "text": "hi",
                                    "mime_type": "text/plain",
                                },
                            },
                        ],
                        "is_error": True,
                        "structured_content": {"ok": False},
                    },
                }
            )
        ]
    )
    snake_call = await _bridge_call(
        link, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "snap"}}
    )
    parsed = mcp_types.CallToolResult.model_validate(snake_call["result"])
    assert parsed.is_error is True
    assert object_mapping(parsed.model_dump())["structured_content"] == {"ok": False}
    assert isinstance(parsed.content[0], mcp_types.ImageContent)
    assert parsed.content[0].mime_type == "image/png"
    assert isinstance(parsed.content[1], mcp_types.ImageContent)
    assert parsed.content[1].mime_type == "image/jpeg"
    assert isinstance(parsed.content[2], mcp_types.AudioContent)
    assert parsed.content[2].mime_type == "audio/wav"
    assert isinstance(parsed.content[3], mcp_types.EmbeddedResource)
    assert parsed.content[3].resource.mime_type == "text/plain"


async def test_bridge_preserves_camelcase_over_snake_case_in_call_result() -> None:
    from mcp import types as mcp_types

    link = _reconnecting_link_with_replies(
        [
            _line(
                {
                    "id": 1,
                    "ok": True,
                    "result": {
                        "content": [{"type": "text", "text": "ok"}],
                        "isError": False,
                        "is_error": True,
                        "structuredContent": {"winner": "camel"},
                        "structured_content": {"winner": "snake"},
                    },
                }
            )
        ]
    )
    precedence_call = await _bridge_call(
        link, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "echo"}}
    )
    parsed = mcp_types.CallToolResult.model_validate(precedence_call["result"])
    assert parsed.is_error is False
    assert object_mapping(parsed.model_dump())["structured_content"] == {"winner": "camel"}


@pytest.mark.parametrize("target", ["browser", "computer"])
def test_wrappers_do_not_import_heavy_third_party_packages(target: str) -> None:
    import subprocess
    import sys

    probe = Path(__file__).with_name("wrapper_import_probe.py")
    out = subprocess.check_output([sys.executable, str(probe), target], text=True)  # noqa: S603
    assert json.loads(out) == [], f"{target} wrapper imported heavy packages: {out.strip()}"
