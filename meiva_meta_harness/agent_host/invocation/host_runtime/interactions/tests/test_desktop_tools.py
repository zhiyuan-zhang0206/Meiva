import asyncio
import tempfile
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import pytest

from base.host.boundary.json_values import is_object_dict
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.desktop_tools import (
    DesktopTools,
)
from meiva_meta_harness.browser_http.external_mcp.protocol import McpToolContext
from meiva_meta_harness.desktop.computer.execute import TOOLS

from .desktop_daemon import IMAGE, fake_desktop_daemon

_AGENT = str(UUID(int=7))


@pytest.fixture
def socket_path() -> Iterator[Path]:
    # A Unix socket path has a short length limit that `tmp_path` can exceed.
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        yield Path(short) / "chrome.sock"


def _context(*, claimed: bool) -> McpToolContext:
    async def require_caller(caller: str) -> str:
        if not claimed:
            raise PermissionError("call claim_identity first")
        return caller

    return McpToolContext(principal=None, require_caller=require_caller, local=True)


async def test_a_call_runs_as_the_claimed_caller_and_keeps_its_image(socket_path: Path) -> None:
    chrome = DesktopTools(chrome_socket=socket_path)
    async with fake_desktop_daemon(socket_path) as seen:
        (published,) = await chrome.descriptors()
        tool = chrome.find("chrome_take_screenshot")
        assert tool is not None and published["name"] == tool.name
        schema = published["inputSchema"]
        assert is_object_dict(schema) and schema["required"] == ["caller"]
        arguments = {"caller": _AGENT, "format": "png"}
        with pytest.raises(PermissionError):
            _ = await tool.call(arguments, _context(claimed=False))
        assert [request["method"] for request in seen] == ["list_tools"]

        result = tool.reply(await tool.call(arguments, _context(claimed=True)))

    assert (result["content"], result["isError"]) == ([IMAGE], False)
    sent = seen[-1]
    assert (sent["tool"], sent["args"], sent["agent_id"]) == (
        "take_screenshot",
        {"format": "png"},
        _AGENT,
    )


async def test_a_first_listing_waits_for_a_chrome_that_is_starting(socket_path: Path) -> None:
    chrome = DesktopTools(chrome_socket=socket_path)
    async with fake_desktop_daemon(socket_path, starting=2):
        (published,) = await chrome.descriptors()
    assert published["name"] == "chrome_take_screenshot"


async def test_a_stopped_chrome_fails_calls_but_not_listing(socket_path: Path) -> None:
    chrome = DesktopTools(chrome_socket=socket_path, list_timeout_s=0.5)
    assert await chrome.descriptors() == ()
    async with fake_desktop_daemon(socket_path):
        listed = await chrome.descriptors()
    # Once seen, the tools stay listed, so a client that lists during a restart keeps them.
    assert await chrome.descriptors() == listed != ()
    tool = chrome.find("chrome_take_screenshot")
    assert tool is not None
    with pytest.raises(RuntimeError, match="not running"):
        _ = await tool.call({"caller": _AGENT}, _context(claimed=True))


async def test_desktop_catalogs_are_requested_concurrently(socket_path: Path) -> None:
    computer = socket_path.with_name("computer.sock")
    desktop = DesktopTools(chrome_socket=socket_path, computer_socket=computer, list_timeout_s=2)
    barrier = asyncio.Barrier(2)
    async with (
        fake_desktop_daemon(socket_path, barrier=barrier),
        fake_desktop_daemon(computer, tools=TOOLS, barrier=barrier),
    ):
        catalog = {tool["name"]: tool["inputSchema"] for tool in await desktop.descriptors()}
    assert "chrome_take_screenshot" in catalog
    assert len(catalog) == len(TOOLS) + 1
    click = catalog["computer_click"]
    assert is_object_dict(click) and click["required"] == ["x", "y", "caller"]
    properties = click["properties"]
    assert is_object_dict(properties) and {"host", "caller"} <= properties.keys()


@pytest.mark.parametrize("slow_chrome", [False, True])
async def test_a_stalled_daemon_cannot_hide_its_peer(socket_path: Path, slow_chrome: bool) -> None:
    computer = socket_path.with_name("computer.sock")
    slow = socket_path if slow_chrome else computer
    ready = (
        fake_desktop_daemon(computer, tools=TOOLS)
        if slow_chrome
        else fake_desktop_daemon(socket_path)
    )
    desktop = DesktopTools(chrome_socket=socket_path, computer_socket=computer, list_timeout_s=0.3)

    async def stall(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        _ = await reader.read()
        writer.close()

    async with (
        await asyncio.start_unix_server(stall, path=slow),
        ready,
    ):
        names = {tool["name"] for tool in await desktop.descriptors()}
    assert ("computer_snapshot" if slow_chrome else "chrome_take_screenshot") in names
    assert ("chrome_take_screenshot" if slow_chrome else "computer_snapshot") not in names


async def test_each_daemon_keeps_its_own_last_good_list(socket_path: Path) -> None:
    computer = socket_path.with_name("computer.sock")
    desktop = DesktopTools(chrome_socket=socket_path, computer_socket=computer, list_timeout_s=0.3)
    async with fake_desktop_daemon(computer, tools=TOOLS):
        names = {tool["name"] for tool in await desktop.descriptors()}
        assert "computer_ax_act" in names and "chrome_take_screenshot" not in names
    async with fake_desktop_daemon(socket_path), fake_desktop_daemon(computer, tools=[{}]):
        listed = {tool["name"] for tool in await desktop.descriptors()}
    assert listed == names | {"chrome_take_screenshot"}


@pytest.mark.parametrize("drop_reply", [False, True])
async def test_no_replay_after_a_daemon_received_an_action(
    socket_path: Path, drop_reply: bool
) -> None:
    desktop = DesktopTools(computer_socket=socket_path, call_timeout_s=0.3)
    seen: list[bytes] = []

    async def lose_reply(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await reader.readline())
        if not drop_reply:
            _ = await reader.read()
        writer.close()

    tool = desktop.find("computer_click")
    assert tool is not None
    async with await asyncio.start_unix_server(lose_reply, path=socket_path):
        with pytest.raises(RuntimeError, match="action may still happen"):
            _ = await tool.call({"caller": _AGENT, "x": 5, "y": 10}, _context(claimed=True))
    assert len(seen) == 1 and b'"click"' in seen[0]
