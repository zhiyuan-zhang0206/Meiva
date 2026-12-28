from __future__ import annotations

import asyncio
import json
import socket
import tempfile
from pathlib import Path
from typing import cast

import pytest

from base.clock.tests.manual_timers import ManualTimers
from meiva_meta_harness.desktop import mcp_socket_bridge
from meiva_meta_harness.desktop.mcp_socket_bridge import SocketLink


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


def _link(reader: FakeReader, writer: FakeWriter) -> SocketLink:
    return SocketLink(
        cast(asyncio.StreamReader, reader),
        cast(asyncio.StreamWriter, writer),
        service_label="desktop MCP daemon",
        timeout_reader=lambda: 1.0,
        extra_fields={},
    )


async def test_request_raises_on_error_response() -> None:
    reader = FakeReader([_line({"id": 1, "ok": False, "error": "boom"})])
    link = _link(reader, FakeWriter())
    with pytest.raises(RuntimeError, match="boom"):
        _ = await link.request({"method": "call_tool", "tool": "x", "args": {}})


async def test_request_raises_on_closed_connection() -> None:
    link = _link(FakeReader([]), FakeWriter())
    with pytest.raises(ConnectionError, match="closed"):
        _ = await link.request({"method": "list_tools"})


async def test_request_raises_on_id_mismatch() -> None:
    """A response carrying the wrong id (stream desync) fails loud, never returns
    another call's result."""
    reader = FakeReader([_line({"id": 99, "ok": True, "result": "wrong"})])
    link = _link(reader, FakeWriter())
    with pytest.raises(RuntimeError, match="!= request"):
        _ = await link.request({"method": "list_tools"})


async def test_shared_socket_bridge_dials_with_bounded_retries() -> None:
    timers = ManualTimers()
    bridge = mcp_socket_bridge
    with tempfile.TemporaryDirectory(prefix="meiva-bridge-", dir="/tmp") as directory:
        root = Path(directory)
        refused_sock = root / "refused.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(refused_sock))
        with pytest.raises(ConnectionError) as error:
            _ = await bridge.dial_unix_socket(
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
