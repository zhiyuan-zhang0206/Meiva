# meiva:note
# Unit tests for the computer MCP bridge's socket link. Covers Link (request/
# response framing + agent-id stamping) and ReconnectingSocketLink (automatic
# reconnect on transport errors). The MCP stdio surface itself is a thin
# pass-through (same shape as the browser wrapper), exercised against a live
# daemon in dev-cluster testing.

from __future__ import annotations

import asyncio
import json

import pytest

from base.clock.tests.manual_timers import ManualTimers
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.computer.mcp_wrapper import Link, ReconnectingSocketLink
from meiva_meta_harness.host.permissions_helper import client
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError

from .slices import short_sock_dir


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


class FailingWriter(FakeWriter):
    def __init__(self, fail_stage: str) -> None:
        super().__init__()
        self.fail_stage = fail_stage

    def write(self, b: bytes) -> None:
        if self.fail_stage == "write":
            raise BrokenPipeError("socket broke")
        super().write(b)

    async def drain(self) -> None:
        if self.fail_stage == "drain":
            raise BrokenPipeError("socket broke")


class FakeReader:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""


class HangingReader(FakeReader):
    async def readline(self) -> bytes:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


def _one_second() -> float:
    return 1.0


def _line(obj: dict[str, object]) -> bytes:
    return (json.dumps(obj) + "\n").encode()


async def test_agent_identity_is_injected_for_each_request() -> None:
    reader = FakeReader(
        [
            _line({"id": 1, "ok": True, "result": None}),
            _line({"id": 2, "ok": True, "result": None}),
        ]
    )
    writer = FakeWriter()
    link = Link(reader, writer, timeout_reader=lambda: 1.0, agent_id=agent_uuid(7))  # type: ignore[arg-type]
    await link.request({"method": "list_tools", "agent_id": str(agent_uuid(99))})
    await link.request({"method": "call_tool", "tool": "click"})
    assert [json.loads(line)["agent_id"] for line in writer.written] == [str(agent_uuid(7))] * 2


# meiva:note
# The ReconnectingSocketLink cases below: reconnect on transport errors. Each replaces
# `_connect_once`, so `_SOCK` is never dialed.
_SOCK = "/nonexistent-wrapper-test.sock"


# meiva:note
# The link dials the socket path it was told, not one derived from this process's environment: a
# real listener at a path of the test's own answers the request and sees the stamped identity.
async def test_the_reconnecting_link_dials_the_socket_it_is_given() -> None:
    d, sock, cleanup = short_sock_dir()
    seen: list[dict[str, object]] = []

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw = object_of(json.loads, await reader.readline())
        assert is_object_dict(raw)
        seen.append(raw)
        writer.write(_line({"id": seen[0]["id"], "ok": True, "result": {"served": True}}))
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(answer, path=str(sock))
    try:
        link = ReconnectingSocketLink(
            sock=str(sock), timeout_reader=_one_second, agent_id=agent_uuid(7)
        )
        assert await link.request({"method": "list_tools"}) == {"served": True}
        assert seen[0]["agent_id"] == str(agent_uuid(7))
    finally:
        server.close()
        await server.wait_closed()
        cleanup(d)


# The computer MCP daemon uses this helper; pin its nested connection budgets here.


def test_connect_exhaustion_closes_every_socket_without_trailing_sleep() -> None:
    timers = ManualTimers()
    d, absent, cleanup = short_sock_dir()
    try:
        with pytest.raises(PermissionsHelperError) as error:
            client.connect(str(absent), sleep=timers.sleep)
        assert f"permissions helper not reachable at {absent}:" in str(error.value)
        assert error.value.__context__ is None
        assert timers.sleeps == [0.2] * 4
    finally:
        cleanup(d)


def test_helper_unclassified_connect_failure_is_not_retried() -> None:
    timers = ManualTimers()
    d, _, cleanup = short_sock_dir()
    try:
        not_a_dir = d / "regular-file"
        not_a_dir.write_text("x")
        with pytest.raises(PermissionsHelperError, match="not reachable"):
            client.connect(str(not_a_dir / "test.sock"), sleep=timers.sleep)
        assert timers.sleeps == []
    finally:
        cleanup(d)
