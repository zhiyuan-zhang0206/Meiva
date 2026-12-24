import tempfile
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import pytest

from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.chrome_tools import (
    SharedChromeTools,
)
from meiva_meta_harness.browser_http.external_mcp.protocol import McpToolContext

from .chrome_daemon import IMAGE, fake_chrome_daemon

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
    chrome = SharedChromeTools(socket_path)
    async with fake_chrome_daemon(socket_path) as seen:
        (published,) = await chrome.descriptors()
        tool = chrome.find("chrome_take_screenshot")
        assert tool is not None and published["name"] == tool.name
        assert published["inputSchema"]["required"] == ["caller"]  # type: ignore[index]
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
    chrome = SharedChromeTools(socket_path)
    async with fake_chrome_daemon(socket_path, starting=2):
        (published,) = await chrome.descriptors()
    assert published["name"] == "chrome_take_screenshot"


async def test_a_stopped_chrome_fails_calls_but_not_listing(socket_path: Path) -> None:
    chrome = SharedChromeTools(socket_path, list_timeout_s=0.5)
    assert await chrome.descriptors() == ()
    async with fake_chrome_daemon(socket_path):
        listed = await chrome.descriptors()
    # Once seen, the tools stay listed, so a client that lists during a restart keeps them.
    assert await chrome.descriptors() == listed != ()
    tool = chrome.find("chrome_take_screenshot")
    assert tool is not None
    with pytest.raises(RuntimeError, match="not running"):
        _ = await tool.call({"caller": _AGENT}, _context(claimed=True))
