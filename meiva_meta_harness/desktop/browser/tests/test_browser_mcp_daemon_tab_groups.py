from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import cast
from uuid import UUID

from mcp import ClientSession, types

from base.clock import SYSTEM_TIMERS
from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_of
from base.host.env.tests import port_lease
from base.log.tests.log_records import LogRecords
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser.mcp_daemon import ChromeMcpDaemon
from meiva_meta_harness.desktop.browser.tab_groups.grouping import AgentTabGroups, ExtensionWorker
from meiva_meta_harness.desktop.browser.tests.fake_browser import FakeBrowser, serve_with_upstream
from meiva_meta_harness.desktop.browser.tests.test_browser_mcp_daemon import (
    FakeUpstream,
    err,
    new_daemon,
    text_of,
)


class RecordingGroups(FakeBrowser):
    def __init__(self, *, order: list[str] | None = None) -> None:
        super().__init__()
        self.events: list[tuple[str, object]] = []
        self.snapshots = 0
        self._order = order

    async def snapshot(self) -> frozenset[str] | None:
        self.snapshots += 1
        self.events.append(("snapshot", self.snapshots))
        return await super().snapshot()

    async def group_new_page(
        self,
        agent_id: UUID,
        before: frozenset[str] | None,
        *,
        on_grouped: Callable[[str], None] | None = None,
    ) -> str | None:
        self.events.append(("group", (agent_id, before)))
        return await super().group_new_page(agent_id, before, on_grouped=on_grouped)

    async def release_target(self, target_id: str) -> None:
        if self._order is not None:
            self._order.append(f"release:{target_id}")
        self.events.append(("release", target_id))
        await super().release_target(target_id)

    async def close_target(self, target_id: str) -> bool:
        if self._order is not None:
            self._order.append(f"close_target:{target_id}")
        return await super().close_target(target_id)

    async def converge_all(self) -> None:
        self.events.append(("converge", len(self.events)))

    def grouped(self) -> list[UUID]:
        found: list[UUID] = []
        for kind, payload in self.events:
            if kind == "group":
                assert isinstance(payload, tuple) and isinstance(payload[0], UUID)
                found.append(payload[0])
        return found


def _grouped_daemon() -> tuple[ChromeMcpDaemon, FakeUpstream, RecordingGroups]:
    up = FakeUpstream()
    groups = RecordingGroups()
    return new_daemon(up, tab_groups=groups), up, groups


async def test_explicit_new_page_is_grouped_around_the_upstream_call() -> None:
    d, up, groups = _grouped_daemon()
    result = await d.call_tool_for_agent("new_page", {"url": "https://a.example/"}, agent_uuid(7))
    assert not result.is_error
    assert groups.events == [("snapshot", 1), ("group", (agent_uuid(7), frozenset({"T1"})))]
    assert [c[0] for c in up.calls] == ["new_page"]


async def test_first_navigate_auto_created_page_is_grouped() -> None:
    d, up, groups = _grouped_daemon()
    result = await d.call_tool_for_agent(
        "navigate_page", {"url": "https://a.example/"}, agent_uuid(7)
    )
    assert not result.is_error
    assert up.pages == {1: "https://a.example/"}
    assert groups.grouped() == [agent_uuid(7)]
    assert d.pages.record_for_page(1) is not None


async def test_only_pages_the_stack_creates_are_grouped() -> None:
    d, up, groups = _grouped_daemon()
    up.pages[99] = "https://user.example/tab"
    up.next_id = 100
    await d.call_tool_for_agent("select_page", {"pageId": 99}, agent_uuid(7))
    await d.call_tool_for_agent("take_snapshot", {}, agent_uuid(7))
    await d.call_tool_for_agent(
        "navigate_page", {"url": "https://user.example/other"}, agent_uuid(7)
    )
    await d.call_tool_for_agent("list_pages", {}, agent_uuid(7))
    assert groups.events == []


async def test_a_failed_new_page_is_not_grouped() -> None:
    class Failing(FakeUpstream):
        async def call_tool(self, name: str, args: dict[str, object]) -> types.CallToolResult:
            if name == "new_page":
                return err("net::ERR_NAME_NOT_RESOLVED")
            return await super().call_tool(name, args)

    groups = RecordingGroups()
    d = new_daemon(Failing(), tab_groups=groups)
    result = await d.call_tool_for_agent(
        "new_page", {"url": "https://nope.invalid/"}, agent_uuid(7)
    )
    assert result.is_error
    assert groups.grouped() == []
    assert d.pages.records == {}


def _closed_local_port() -> int:
    return port_lease.lease_ports(1, rng=random.SystemRandom())[0]


async def test_grouping_failure_leaves_the_page_created_and_selected_without_a_ttl_record(
    loguru_records: LogRecords,
) -> None:
    up = FakeUpstream()
    closed_port = _closed_local_port()
    d = new_daemon(
        up,
        tab_groups=AgentTabGroups(
            closed_port,
            asyncio.TaskGroup(),
            worker=ExtensionWorker(closed_port, timers=SYSTEM_TIMERS),
        ),
    )

    explicit = await d.call_tool_for_agent("new_page", {"url": "https://a.example/"}, agent_uuid(7))
    auto = await d.call_tool_for_agent(
        "navigate_page", {"url": "https://b.example/"}, agent_uuid(8)
    )

    assert not explicit.is_error and not auto.is_error
    assert text_of(explicit) == "  1: https://a.example/ [selected]"
    assert d.pages.affinity.get(agent_uuid(7)) == 1
    assert d.pages.affinity.get(agent_uuid(8)) == 2
    assert d.pages.records == {}
    warnings = loguru_records.messages("WARNING")
    assert warnings, "a grouping failure must leave a trace"
    # meiva:note
    # The same unreadable Chrome also stops the agent's selection from being saved for a
    # restart; that is a warning of its own, never an error of the call.
    assert all("tab group" in m or "to save agent" in m for m in warnings)


class WedgedChrome:
    def __init__(self) -> None:
        self.listings = 0
        self.server: asyncio.Server | None = None
        self.port = 0
        self._writers: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> WedgedChrome:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        addr = object_of(self.server.sockets[0].getsockname)
        assert isinstance(addr, tuple) and isinstance(addr[1], int)
        self.port = addr[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self.server is not None
        self.server.close()
        for writer in self._writers:
            writer.close()
        await self.server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        request = await reader.readuntil(b"\r\n\r\n")
        path = request.split()[1].decode()
        if path == "/json/list":
            self.listings += 1
            targets = [{"id": "T1", "type": "page"}]
            if self.listings > 1:
                targets.append({"id": "T2", "type": "page"})
            body = json.dumps(targets)
        elif path == "/json/version":
            body = json.dumps(
                {"webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/browser/x"}
            )
        else:
            await asyncio.Event().wait()
            return
        head = (
            f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
        )
        writer.write(f"{head}Connection: close\r\n\r\n{body}".encode())
        await writer.drain()
        writer.close()


async def test_a_stuck_grouping_neither_delays_new_page_nor_holds_the_daemon_lock() -> None:
    async with WedgedChrome() as chrome, asyncio.TaskGroup() as tasks:
        groups = AgentTabGroups(
            chrome.port,
            tasks,
            worker=ExtensionWorker(chrome.port, timers=SYSTEM_TIMERS),
        )
        d = new_daemon(FakeUpstream(), tab_groups=groups)
        try:
            created = await asyncio.wait_for(
                d.call_tool_for_agent("new_page", {"url": "https://a.example/"}, agent_uuid(7)),
                timeout=3,
            )
            other = await asyncio.wait_for(
                d.call_tool_for_agent("list_pages", {}, agent_uuid(8)), timeout=1
            )
            assert not created.is_error and not other.is_error
            assert chrome.listings == 2
            stuck = [
                t for t in asyncio.all_tasks() if t.get_name() == f"tab-group-agent-{agent_uuid(7)}"
            ]
            assert len(stuck) == 1 and not stuck[0].done()
        finally:
            groups.cancel_pending()


async def test_close_page_ungroups_the_last_tab_before_the_upstream_closes_it() -> None:
    # meiva:note
    # The ungroup must land BEFORE the close: Chrome saves a group whose last tab
    # closes, and a saved group can no longer be reached.
    # meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
    order: list[str] = []

    class OrderedUpstream(FakeUpstream):
        async def call_tool(self, name: str, args: dict[str, object]) -> types.CallToolResult:
            if name == "close_page":
                order.append("close_page")
            return await super().call_tool(name, args)

    groups = RecordingGroups(order=order)
    d = new_daemon(OrderedUpstream(), tab_groups=groups)
    await d.call_tool_for_agent("new_page", {"url": "https://a.example/"}, agent_uuid(7))

    result = await d.call_tool_for_agent("close_page", {"pageId": 1}, agent_uuid(7))

    assert not result.is_error
    assert order == ["release:T2", "close_page"], order


# meiva:note
# The daemon's half of the invariant: serving an upstream connection converges the
# agents' groups once, before any page is created -- daemon start and every
# reconnect. Chrome is unreachable here on purpose: the attempt itself is the
# contract, and a failed convergence must degrade to one warning, never to a
# failed start.
# meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
class _StubUpstream:
    async def send_ping(self) -> None:
        return None


async def test_a_served_connection_converges_the_agents_groups_first(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    stop = asyncio.Event()
    # meiva:note
    # A duck-typed session: this test drives the daemon's own serve loop, and the one
    # method it uses upstream (`send_ping`) is all the loop needs.
    upstream = cast("ClientSession", _StubUpstream())
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(
            serve_with_upstream(
                home=tmp_path,
                browser_cdp_port=_closed_local_port(),
                stop=stop,
                upstream=upstream,
                current_stack=None,
                clock=system_clock(),
            )
        )
        messages: list[str] = []
        converged: list[str] = []
        unpinned: list[str] = []
        for _ in range(200):
            messages = loguru_records.messages("WARNING")
            converged = [m for m in messages if "converge the agents' tab groups" in m]
            unpinned = [m for m in messages if "auto_pin_new_tab_groups" in m]
            if converged and unpinned:
                break
            await asyncio.sleep(0.01)
        stop.set()

    assert converged and unpinned, messages
