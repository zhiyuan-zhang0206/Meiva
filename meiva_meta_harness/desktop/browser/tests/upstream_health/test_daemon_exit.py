# meiva:note
# What a slow call and a dying upstream do to the browser-mcp daemon as a whole: the
# call fails alone and the daemon stays; a death ends the daemon and says why.
from __future__ import annotations

import asyncio
import random
import shutil
import tempfile
from pathlib import Path
from typing import cast

import anyio
import pytest
from mcp import ClientSession, types
from mcp.shared.exceptions import MCPError
from mcp.types import REQUEST_TIMEOUT

from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_mapping
from base.host.env.tests import port_lease
from base.log.tests.log_records import LogRecords
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser.mcp_upstream import UpstreamCallTimeoutError
from meiva_meta_harness.desktop.browser.tests.fake_browser import serve_with_upstream
from meiva_meta_harness.desktop.browser.tests.test_browser_mcp_daemon import (
    FakeUpstream,
    new_daemon,
)


# meiva:note
# Its first `take_snapshot` outlives the read timeout; the session still answers pings.
class SlowThenFineUpstream(FakeUpstream):
    def __init__(self) -> None:
        super().__init__()
        self.timeouts = 1

    async def send_ping(self) -> None:
        return None

    async def call_tool(self, name: str, args: dict[str, object]) -> types.CallToolResult:
        if name == "take_snapshot" and self.timeouts:
            self.timeouts -= 1
            raise MCPError(code=REQUEST_TIMEOUT, message="Request 'tools/call' timed out")
        return await super().call_tool(name, args)


async def test_a_slow_call_costs_its_agent_the_call_and_nobody_the_browser() -> None:
    up = SlowThenFineUpstream()
    d = new_daemon(up)
    await d.call_tool_for_agent("new_page", {"url": "https://a.example/"}, agent_uuid(7))

    with pytest.raises(UpstreamCallTimeoutError):
        await d.call_tool_for_agent("take_snapshot", {}, agent_uuid(7))

    assert not d.dead.is_set()
    # meiva:note
    # the page stays selected
    assert d.pages.affinity.get(agent_uuid(7)) == 1
    assert not (await d.call_tool_for_agent("take_snapshot", {}, agent_uuid(7))).is_error


class StubSession:
    def __init__(self, ping_error: Exception | None) -> None:
        self.ping_error = ping_error

    async def send_ping(self) -> None:
        if self.ping_error is not None:
            raise self.ping_error


def _free_port() -> int:
    return port_lease.lease_ports(1, rng=random.SystemRandom())[0]


async def _serve(home: Path, session: StubSession, stop: asyncio.Event) -> None:
    await serve_with_upstream(
        home=home,
        browser_cdp_port=_free_port(),
        stop=stop,
        upstream=cast(ClientSession, session),
        current_stack=None,
        clock=system_clock(),
    )


# meiva:note
# A unix socket path only fits under a short directory on every host.
def _short_home() -> Path:
    return Path(tempfile.mkdtemp(prefix="mm-", dir="/tmp"))


async def test_a_dead_upstream_ends_the_daemon_and_says_why(
    loguru_records: LogRecords,
) -> None:
    home = _short_home()
    try:
        with pytest.raises(ExceptionGroup, match="unhandled errors"):
            await asyncio.wait_for(
                _serve(home, StubSession(anyio.ClosedResourceError()), asyncio.Event()), 20
            )
    finally:
        shutil.rmtree(home)

    assert any("daemon exiting: upstream_exited" in m for m in loguru_records.messages())


async def test_a_stop_ends_the_daemon_as_stopped_not_as_a_death(
    loguru_records: LogRecords,
) -> None:
    home = _short_home()
    stop = asyncio.Event()
    try:
        serving = asyncio.create_task(_serve(home, StubSession(None), stop))
        await asyncio.sleep(0.3)
        stop.set()
        await asyncio.wait_for(serving, 20)
    finally:
        shutil.rmtree(home)

    exits = [
        object_mapping(r)
        for r in loguru_records
        if isinstance((msg := object_mapping(r)["message"]), str) and "daemon exiting" in msg
    ]
    assert [str(r["message"]).rsplit(": ", 1)[1] for r in exits] == ["stopped"]
    assert getattr(exits[0]["level"], "name", None) == "INFO"
