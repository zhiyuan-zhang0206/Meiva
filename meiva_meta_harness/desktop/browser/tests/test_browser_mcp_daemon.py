from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import cast
from uuid import uuid4

import anyio
import pytest
from mcp import ClientSession, types
from mcp.shared.exceptions import MCPError

from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.native_process.loaded_commit import LoadedCommit
from base.paths import desktop_peer_socket
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser import page_lifecycle
from meiva_meta_harness.desktop.browser.mcp_daemon import (
    ChromeMcpDaemon,
    build_entry_wiring,
    handle_client,
    selected_id,
    text_of,
)
from meiva_meta_harness.desktop.browser.mcp_upstream import UpstreamGuard
from meiva_meta_harness.desktop.browser.tab_groups.grouping import AgentTabGroups
from meiva_meta_harness.desktop.browser.tab_groups.page_registry import PageRegistry
from meiva_meta_harness.desktop.browser.tab_groups.page_store import RecordStore, SelectionStore
from meiva_meta_harness.desktop.browser.tests.fake_browser import (
    FakeBrowser,
    MemorySelection,
    MemoryStore,
)
from meiva_meta_harness.desktop.sidecar_launch import SidecarLaunch


def test_entry_wiring_uses_host_home_from_companion_environment() -> None:
    root = Path("/fixture")
    homes = ProcessHomes(root, root / "host", root / "data")
    env = process_environment(ProcessKind.BROWSER_COMPANION, environ={"TZ": "UTC"}, homes=homes)
    assert env["MEIVA_NODE_HOME"] == str(homes.host_home)
    assert env["MEIVA_HOME"] == str(homes.meiva_home)
    wiring = build_entry_wiring(
        env=env,
        image=LoadedCommit(root, None),
        homes=ProcessHomes.from_environment(env, user_home=root),
        launch=SidecarLaunch("local"),
    )
    assert wiring.process_home == homes.meiva_home
    assert wiring.host_home == homes.host_home
    assert wiring.peer_socket == homes.host_home / "run" / "desktop-peer.sock"
    assert wiring.peer_socket != desktop_peer_socket(homes.meiva_home)


class FakeUpstream:
    def __init__(self) -> None:
        self.next_id = 1
        self.pages: dict[int, str] = {}
        self.selected: int | None = None
        self.browser: FakeBrowser | None = None
        self.calls: list[tuple[str, dict[str, object], int | None]] = []

    async def list_tools(self) -> types.ListToolsResult:
        tool = types.Tool(
            name="take_snapshot",
            description="",
            input_schema={"properties": {"pageId": {"type": "number"}}, "required": ["pageId"]},
        )
        return types.ListToolsResult(tools=[tool])

    def _new_page(self, args: dict[str, object]) -> types.CallToolResult:
        pid = self.next_id
        self.next_id += 1
        url = args.get("url", "about:blank")
        assert isinstance(url, str)
        self.pages[pid] = url
        self.selected = pid
        if self.browser is not None:
            self.browser.upstream_page_created(pid, url)
        return self._listing()

    def _select_page(self, args: dict[str, object]) -> types.CallToolResult:
        pid = args["pageId"]
        assert isinstance(pid, int)
        if pid not in self.pages:
            return err("No page with that id")
        self.selected = pid
        return self._listing()

    def _close_page(self, args: dict[str, object]) -> types.CallToolResult:
        pid = args["pageId"]
        assert isinstance(pid, int)
        self.pages.pop(pid, None)
        if self.browser is not None:
            self.browser.upstream_page_closed(pid)
        if self.selected == pid:
            self.selected = None
        return self._listing()

    def _navigate_page(self, args: dict[str, object]) -> types.CallToolResult:
        if self.selected is None:
            return err("No page selected")
        url = args.get("url", "about:blank")
        assert isinstance(url, str)
        self.pages[self.selected] = url
        return _ok(f"navigated page {self.selected}")

    async def call_tool(self, name: str, args: dict[str, object]) -> types.CallToolResult:
        self.calls.append((name, dict(args), self.selected))
        if name == "new_page":
            return self._new_page(args)
        if name == "select_page":
            return self._select_page(args)
        if name == "close_page":
            return self._close_page(args)
        if name == "list_pages":
            return self._listing()
        if name == "navigate_page":
            return self._navigate_page(args)
        page = args.get("pageId", self.selected)
        if page is None:
            return err("No page selected")
        return _ok(f"ran {name} on page {page}")

    def _listing(self) -> types.CallToolResult:
        lines: list[str] = []
        for pid, url in self.pages.items():
            line = f"  {pid}: {url}"
            if pid == self.selected:
                line += " [selected]"
            lines.append(line)
        return _ok("\n".join(lines))


def _ok(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=False)


def err(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True)


# meiva:note
# A daemon over ``upstream``. Without ``tab_groups`` it gets a fresh ``FakeBrowser``
# bound to the upstream; pass an existing one (and ``store``) to model a daemon restart.
def new_daemon(
    upstream: FakeUpstream | ListingUpstream,
    tab_groups: AgentTabGroups | FakeBrowser | None = None,
    *,
    default_ttl_seconds: float = page_lifecycle.DEFAULT_PAGE_TTL_SECONDS,
    store: RecordStore | None = None,
    selection: SelectionStore | None = None,
    clock: Clock | None = None,
) -> ChromeMcpDaemon:
    browser: AgentTabGroups | FakeBrowser = tab_groups if tab_groups is not None else FakeBrowser()
    if isinstance(browser, FakeBrowser) and isinstance(upstream, FakeUpstream):
        browser.bind(upstream)
    groups = cast("AgentTabGroups", browser)
    session = cast("ClientSession", upstream)
    return ChromeMcpDaemon(
        session,
        PageRegistry(
            default_ttl_seconds=default_ttl_seconds,
            clock=clock or system_clock(),
            store=store or MemoryStore(),
            selection_store=selection or MemorySelection(),
        ),
        groups,
        UpstreamGuard(session, SYSTEM_TIMERS),
    )


# meiva:note
# The fake Chrome behind a daemon built by ``new_daemon``.
def chrome(d: ChromeMcpDaemon) -> FakeBrowser:
    assert isinstance(d.tab_groups, FakeBrowser)
    return d.tab_groups


# meiva:note
# A tab the user opened: the upstream lists it, Chrome has it, no tab group holds it.
def add_user_page(d: ChromeMcpDaemon, up: FakeUpstream, page_id: int, url: str) -> str:
    up.pages[page_id] = url
    chrome(d).upstream_page_created(page_id, url)
    return chrome(d).target_of_upstream_page(page_id)


def browser_daemon_with_fake_upstream() -> tuple[ChromeMcpDaemon, FakeUpstream]:
    up = FakeUpstream()
    return new_daemon(up), up


async def test_two_connections_do_not_clobber() -> None:
    d, up = browser_daemon_with_fake_upstream()
    _, a_page = await d.call_tool("new_page", {"url": "a"}, None)
    _, b_page = await d.call_tool("new_page", {"url": "b"}, None)
    assert (a_page, b_page) == (1, 2)
    assert up.selected == 2

    res, a_page = await d.call_tool("take_snapshot", {}, a_page)
    assert text_of(res) == "ran take_snapshot on page 1"
    assert a_page == 1
    assert up.calls[-1] == ("take_snapshot", {"pageId": 1}, 1)


async def test_unknown_argument_is_rejected_before_anything_reaches_chrome() -> None:
    d, up = browser_daemon_with_fake_upstream()
    _, page = await d.call_tool("new_page", {"url": "a"}, None)
    up.calls.clear()

    with pytest.raises(ValueError, match=r"'take_snapshot' got unknown argument.*bogus"):
        await d.call_tool("take_snapshot", {"bogus": "value"}, page)
    with pytest.raises(ValueError, match=r"'take_snapshot' got unknown argument.*bogus"):
        await d.call_tool_for_agent("take_snapshot", {"bogus": "value"}, agent_uuid(7))
    for bad_host in ("", "   ", "bad\nhost", 123):
        with pytest.raises((TypeError, ValueError), match="host"):
            await d.call_tool("take_snapshot", {"host": bad_host}, page)
        with pytest.raises((TypeError, ValueError), match="host"):
            await d.call_tool_for_agent("take_snapshot", {"host": bad_host}, agent_uuid(7))
    assert up.calls == []


@pytest.mark.parametrize(
    ("tool", "args", "instead"),
    [
        ("resize_page", {"width": 1, "height": 1}, "emulate"),
        ("new_page", {"url": "a", "isolatedContext": "x"}, "headless"),
        ("select_page", {"pageId": 1, "bringToFront": True}, "without it"),
    ],
)
async def test_what_would_disturb_the_user_never_reaches_chrome(
    tool: str, args: dict[str, object], instead: str
) -> None:
    d, up = browser_daemon_with_fake_upstream()
    with pytest.raises(ValueError, match=instead):
        await d.call_tool_for_agent(tool, args, agent_uuid(7))
    assert up.calls == []


async def test_only_an_agents_new_page_is_forced_into_the_background() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "a"}, agent_uuid(7))
    # No agent: a link the user clicked in the desktop app, which must come to the front.
    await d.call_tool("new_page", {"url": "b"}, None)
    opened = [args for name, args, _ in up.calls if name == "new_page"]
    assert opened == [{"url": "a", "background": True}, {"url": "b"}]


async def test_page_scoped_no_current_refuses_to_touch_global() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool("new_page", {"url": "other"}, None)
    up.calls.clear()

    res, page = await d.call_tool("take_snapshot", {}, None)
    assert res.is_error and "No page selected" in text_of(res)
    assert page is None
    assert up.calls == []


async def test_repin_failure_falls_back_to_no_page() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool("new_page", {"url": "real"}, None)
    res, page = await d.call_tool("take_snapshot", {}, 99)
    assert res.is_error and "No page selected" in text_of(res)
    assert page is None
    assert "take_snapshot" not in [c[0] for c in up.calls]


def test_selected_id_parses_isolated_context_suffix() -> None:
    text = "  29: Discord (https://discord.com/app) [selected] isolatedContext=reg-7"
    assert selected_id(_ok(text)) == 29
    assert selected_id(_ok("  1: https://a\n  2: https://b isolatedContext=x")) is None


def test_selected_id_rejects_marker_inside_title() -> None:
    assert selected_id(_ok("  3: my [selected] title (https://url)")) is None
    line = "  3: my [selected] title (https://url) [selected] isolatedContext=reg-7"
    assert selected_id(_ok(line)) == 3


async def test_call_tool_flags_dead_and_raises_on_upstream_death() -> None:
    d = new_daemon(DiesOnCallUpstream())
    with pytest.raises(RuntimeError, match="upstream session is down"):
        await d.call_tool("new_page", {}, None)
    assert d.dead.is_set()


class ListingUpstream:
    async def list_tools(self) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[])


class DiesOnCallUpstream(ListingUpstream):
    async def call_tool(self, name: str, args: dict[str, object]) -> types.CallToolResult:
        raise anyio.ClosedResourceError


class OtherMCPErrorUpstream(ListingUpstream):
    async def call_tool(self, name: str, args: dict[str, object]) -> types.CallToolResult:
        raise MCPError(code=-32602, message="Invalid params")


async def test_other_mcp_error_does_not_flag_dead() -> None:
    d = new_daemon(OtherMCPErrorUpstream())
    with pytest.raises(MCPError):
        await d.call_tool("list_pages", {}, None)
    assert not d.dead.is_set()


def _short_sock_dir() -> tuple[Path, Path, Callable[[Path], None]]:
    import shutil
    import tempfile

    d = Path(tempfile.mkdtemp(prefix="meiva-mcp-", dir="/tmp"))
    sock = d / "mcp.sock"
    return d, sock, shutil.rmtree


async def test_socket_in_use_false_when_nobody_listens() -> None:
    from meiva_meta_harness.desktop.browser import mcp_daemon

    d, sock, cleanup = _short_sock_dir()
    try:
        assert await mcp_daemon.socket_in_use(sock) is False
    finally:
        cleanup(d)


async def test_socket_in_use_true_when_listener_present() -> None:
    from meiva_meta_harness.desktop.browser import mcp_daemon

    d, sock, cleanup = _short_sock_dir()
    server = await asyncio.start_unix_server(lambda _r, w: w.close(), path=str(sock))
    try:
        assert await mcp_daemon.socket_in_use(sock) is True
    finally:
        server.close()
        await server.wait_closed()
        cleanup(d)


async def test_agent_affinity_shares_page_across_connections() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "a"}, agent_uuid(7))
    assert d.pages.affinity.get(agent_uuid(7)) == 1
    res = await d.call_tool_for_agent("take_snapshot", {}, agent_uuid(7))
    assert res.is_error is False
    assert ("select_page", {"pageId": 1}, 1) in up.calls
    assert up.calls[-1] == ("take_snapshot", {"pageId": 1}, 1)


async def test_agent_affinity_isolated_between_agents() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "a"}, agent_uuid(7))
    await d.call_tool_for_agent("new_page", {"url": "b"}, agent_uuid(8))
    res = await d.call_tool_for_agent("take_snapshot", {}, agent_uuid(7))
    assert res.is_error is False
    assert up.calls[-1] == ("take_snapshot", {"pageId": 1}, 1)


async def test_agent_affinity_repin_failure_drops_slot() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "a"}, agent_uuid(7))
    up.pages.clear()
    up.selected = None
    res = await d.call_tool_for_agent("take_snapshot", {}, agent_uuid(7))
    assert res.is_error is True
    assert d.pages.affinity.get(agent_uuid(7)) is None


async def test_agent_affinity_management_tools_update_slot() -> None:
    d, _up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "a"}, agent_uuid(7))
    await d.call_tool_for_agent("new_page", {"url": "b"}, agent_uuid(7))
    assert d.pages.affinity.get(agent_uuid(7)) == 2
    await d.call_tool_for_agent("select_page", {"pageId": 1}, agent_uuid(7))
    assert d.pages.affinity.get(agent_uuid(7)) == 1
    await d.call_tool_for_agent("close_page", {"pageId": 1}, agent_uuid(7))
    assert d.pages.affinity.get(agent_uuid(7)) is None


async def test_handle_client_agent_id_adopts_agent_page(tmp_path: Path) -> None:
    import contextlib

    up = FakeUpstream()
    daemon_ref: list[ChromeMcpDaemon | None] = [new_daemon(up)]
    sock_path = Path(tempfile.gettempdir()) / f"meiva-bmd-{uuid4().hex}.sock"
    server = await asyncio.start_unix_server(
        lambda r, w: handle_client(r, w, daemon_ref), path=sock_path
    )
    assert sock_path.exists()

    async def roundtrip(payload: dict[str, object]) -> dict[str, object]:
        reader, writer = await asyncio.open_unix_connection(path=sock_path)
        writer.write((json.dumps(payload) + "\n").encode())
        await writer.drain()
        line = await reader.readline()
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        parsed = object_of(json.loads, line)
        assert is_object_dict(parsed)
        return parsed

    resp1 = await roundtrip(
        {
            "id": 1,
            "method": "call_tool",
            "tool": "new_page",
            "args": {"url": "a"},
            "agent_id": str(agent_uuid(7)),
        }
    )
    assert resp1["ok"] is True
    resp2 = await roundtrip(
        {
            "id": 1,
            "method": "call_tool",
            "tool": "take_snapshot",
            "args": {},
            "agent_id": str(agent_uuid(7)),
        }
    )
    assert resp2["ok"] is True
    result = resp2["result"]
    assert is_object_dict(result)
    content = result["content"]
    assert is_object_list(content)
    first = content[0]
    assert is_object_dict(first)
    text = first["text"]
    assert isinstance(text, str)
    assert "page 1" in text

    server.close()
    await server.wait_closed()
    sock_path.unlink(missing_ok=True)


def expire(d: ChromeMcpDaemon, page_id: int) -> None:
    target_id = d.pages.page_targets[page_id]
    d.pages.set_deadline(target_id, d.pages.now() - 1.0)


def ttl_remaining(d: ChromeMcpDaemon, page_id: int) -> float:
    record = d.pages.record_for_page(page_id)
    assert record is not None
    return record.expires_at - d.pages.now()


class TitledListing(FakeUpstream):
    def __init__(self) -> None:
        super().__init__()
        self.isolated: dict[int, str] = {}

    def _listing(self) -> types.CallToolResult:
        lines: list[str] = []
        for pid, url in self.pages.items():
            line = f"  {pid}: Page {pid} ({url})"
            if pid == self.selected:
                line += " [selected]"
            if pid in self.isolated:
                line += f" isolatedContext={self.isolated[pid]}"
            lines.append(line)
        return _ok("\n".join(lines))


__all__ = ["TitledListing"]
