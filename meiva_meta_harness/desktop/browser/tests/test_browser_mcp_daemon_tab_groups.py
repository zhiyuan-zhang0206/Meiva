from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from base.clock import SYSTEM_TIMERS
from base.clock.tests.fakes import system_clock
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser import page_lifecycle
from meiva_meta_harness.desktop.browser.mcp_daemon import ChromeMcpDaemon, serve_with_upstream
from meiva_meta_harness.desktop.browser.tab_groups.grouping import AgentTabGroups, ExtensionWorker
from meiva_meta_harness.desktop.browser.tests.fake_browser import FakeBrowser
from meiva_meta_harness.desktop.browser.tests.test_browser_mcp_daemon import (
    FakeUpstream,
    err,
    new_daemon,
    text_of,
)


class RecordingGroups(FakeBrowser):
    def __init__(self, *, order: list[str] | None = None) -> None:
        super().__init__()
        self.events: list[tuple[str, Any]] = []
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

    def grouped(self) -> list[int]:
        return [payload[0] for kind, payload in self.events if kind == "group"]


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


async def test_one_agent_many_pages_and_two_agents_are_told_apart_by_agent_id() -> None:
    d, _up, groups = _grouped_daemon()
    await d.call_tool_for_agent("new_page", {"url": "a"}, agent_uuid(7))
    await d.call_tool_for_agent("new_page", {"url": "b"}, agent_uuid(8))
    await d.call_tool_for_agent("new_page", {"url": "c"}, agent_uuid(7))
    assert groups.grouped() == [agent_uuid(7), agent_uuid(8), agent_uuid(7)]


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


async def test_isolated_context_page_is_left_out_of_grouping() -> None:
    d, up, groups = _grouped_daemon()
    result = await d.call_tool_for_agent(
        "new_page",
        {"url": "https://discord.com/app", "isolatedContext": f"reg-{agent_uuid(7)}"},
        agent_uuid(7),
    )
    assert not result.is_error
    assert up.isolated_contexts == {1: f"reg-{agent_uuid(7)}"}
    assert groups.grouped() == []
    # meiva:note
    # recorded at creation, never grouped: it is closed at its deadline on the record alone
    record = d.pages.record_for_page(1)
    assert record is not None and not record.grouped


async def test_a_failed_new_page_is_not_grouped() -> None:
    class Failing(FakeUpstream):
        async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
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


async def test_agentless_legacy_connection_is_not_grouped() -> None:
    d, _up, groups = _grouped_daemon()
    await d.call_tool("new_page", {"url": "a"}, None)
    await d.call_tool("navigate_page", {"url": "b"}, None)
    assert groups.events == []


def _closed_local_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def test_grouping_failure_leaves_the_page_created_and_selected_without_a_ttl_record(
    loguru_records: list[dict[str, Any]],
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
    assert d.pages.get_agent_page(agent_uuid(7)) == 1
    assert d.pages.get_agent_page(agent_uuid(8)) == 2
    assert d.pages.records == {}
    warnings = [r for r in loguru_records if r["level"].name == "WARNING"]
    assert warnings, "a grouping failure must leave a trace"
    # meiva:note
    # The same unreadable Chrome also stops the agent's selection from being saved for a
    # restart; that is a warning of its own, never an error of the call.
    assert all("tab group" in r["message"] or "to save agent" in r["message"] for r in warnings)


class WedgedChrome:
    def __init__(self) -> None:
        self.listings = 0
        self.server: asyncio.Server | None = None
        self.port = 0
        self._writers: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> WedgedChrome:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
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
            started = time.monotonic()
            created = await asyncio.wait_for(
                d.call_tool_for_agent("new_page", {"url": "https://a.example/"}, agent_uuid(7)),
                timeout=3,
            )
            other = await asyncio.wait_for(
                d.call_tool_for_agent("list_pages", {}, agent_uuid(8)), timeout=1
            )
            assert not created.is_error and not other.is_error
            assert time.monotonic() - started < 3
            assert chrome.listings == 2
            stuck = [
                t for t in asyncio.all_tasks() if t.get_name() == f"tab-group-agent-{agent_uuid(7)}"
            ]
            assert len(stuck) == 1 and not stuck[0].done()
        finally:
            groups.cancel_pending()


async def _agent_with_one_page(
    groups: RecordingGroups | None = None,
) -> tuple[ChromeMcpDaemon, FakeUpstream, RecordingGroups]:
    up = FakeUpstream()
    chrome = groups or RecordingGroups()
    d = new_daemon(up, tab_groups=chrome)
    await d.call_tool_for_agent("new_page", {"url": "http://localhost:9/dev"}, agent_uuid(7))
    up.calls.clear()
    return d, up, chrome


async def test_release_closes_every_page_of_the_agent_by_target_not_through_close_page() -> None:
    d, up, chrome = await _agent_with_one_page()
    await d.call_tool_for_agent("new_page", {"url": "http://localhost:9/dev-2"}, agent_uuid(7))
    up.calls.clear()
    assert await page_lifecycle.release_agent_page(d, agent_uuid(7)) == 2
    assert len(chrome.closed) == 2
    assert [name for name, _args, _sel in up.calls] == []


async def test_hard_ttl_reaper_closes_by_target() -> None:
    d, up, chrome = await _agent_with_one_page()
    assert d.pages.record_for_page(1) is not None
    d.pages.set_deadline(d.pages.page_targets[1], d.pages.now() - 1.0)
    assert await page_lifecycle.reap_expired_pages(d) == 1
    assert len(chrome.closed) == 1
    assert up.pages == {}


async def test_the_public_surface_is_the_grouping_contract_and_one_ungroup() -> None:
    # meiva:note
    # `release_target` is the one call that can destroy a group, and it exists
    # because Chrome saves a group whose last tab closes: without it every close
    # leaves a saved group that the title lookup can no longer see. The decision
    # about WHICH tab may be ungrouped stays in the extension (`meivaUngroupLast`
    # checks the title and the single member), so this side never names a group.
    # The two reads/closes the page ledger needs (`tab_state`, `close_target`) go
    # through the same door; keep the surface at these names, a new helper here
    # would be a second write path to reconcile.
    # meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
    public = {n for n in dir(AgentTabGroups) if not n.startswith("_")}
    assert public == {
        "snapshot",
        "group_new_page",
        "release_target",
        "converge_all",
        "cancel_pending",
        "tab_state",
        "close_target",
        "new_target",
    }


async def test_close_page_ungroups_the_last_tab_before_the_upstream_closes_it() -> None:
    # meiva:note
    # The ungroup must land BEFORE the close: Chrome saves a group whose last tab
    # closes, and a saved group can no longer be reached.
    # meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
    order: list[str] = []

    class OrderedUpstream(FakeUpstream):
        async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
            if name == "close_page":
                order.append("close_page")
            return await super().call_tool(name, args)

    groups = RecordingGroups(order=order)
    d = new_daemon(OrderedUpstream(), tab_groups=groups)
    await d.call_tool_for_agent("new_page", {"url": "https://a.example/"}, agent_uuid(7))

    result = await d.call_tool_for_agent("close_page", {"pageId": 1}, agent_uuid(7))

    assert not result.is_error
    assert order == ["release:T2", "close_page"], order


async def test_release_of_an_agents_pages_closes_each_through_the_target_door() -> None:
    # meiva:note
    # `release_agent_page` (the termination hook) closes by target through
    # `AgentTabGroups.close_target`, which ungroups the last tab itself (see the
    # tab_groups tests); the upstream's `close_page` is not involved.
    # meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
    order: list[str] = []
    groups = RecordingGroups(order=order)
    up = FakeUpstream()
    d = new_daemon(up, tab_groups=groups)
    await d.call_tool_for_agent("new_page", {"url": "https://a.example/"}, agent_uuid(7))
    await d.call_tool_for_agent("new_page", {"url": "https://b.example/"}, agent_uuid(7))
    up.calls.clear()

    await page_lifecycle.release_agent_page(d, agent_uuid(7))

    assert order == ["close_target:T2", "close_target:T3"], order
    assert up.calls == []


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
    tmp_path: Path, loguru_records: list[dict[str, Any]]
) -> None:
    stop = asyncio.Event()
    # meiva:note
    # A duck-typed session: this test drives the daemon's own serve loop, and the one
    # method it uses upstream (`send_ping`) is all the loop needs.
    upstream: Any = _StubUpstream()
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
            messages = [r["message"] for r in loguru_records if r["level"].name == "WARNING"]
            converged = [m for m in messages if "converge the agents' tab groups" in m]
            unpinned = [m for m in messages if "auto_pin_new_tab_groups" in m]
            if converged and unpinned:
                break
            await asyncio.sleep(0.01)
        stop.set()

    assert converged and unpinned, messages


async def test_remote_tabs_stay_with_the_agent_who_opened_them() -> None:
    upstream = FakeUpstream()
    daemon = new_daemon(upstream)
    first = await daemon.call_tool_for_agent(
        "new_page", {"url": "https://first.test"}, agent_uuid(70), remote=True
    )
    second = await daemon.call_tool_for_agent(
        "new_page", {"url": "https://second.test"}, agent_uuid(71), remote=True
    )
    assert "first.test" in text_of(first)
    assert "first.test" not in text_of(second)
    with pytest.raises(ValueError, match="does not belong"):
        await daemon.call_tool_for_agent("close_page", {"pageId": 1}, agent_uuid(71), remote=True)
    with pytest.raises(ValueError, match="does not belong"):
        await daemon.call_tool_for_agent(
            "take_snapshot", {"pageId": 2}, agent_uuid(70), remote=True
        )
    snapshot = await daemon.call_tool_for_agent("take_snapshot", {}, agent_uuid(70), remote=True)
    assert text_of(snapshot) == "ran take_snapshot on page 1"
    assert upstream.pages == {1: "https://first.test", 2: "https://second.test"}
