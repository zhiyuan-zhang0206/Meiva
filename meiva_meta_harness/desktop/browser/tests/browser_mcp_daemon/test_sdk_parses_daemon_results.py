# meiva:note
# The contract between the browser daemon and the SDK that dials it directly: results travel from the real connection handler over a unix socket into `meiva.mcps.chrome`, with no hand-written reply in between.
from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import types

from base.host.env.agent_env import AGENT_ID_ENV, CHROME_MCP_SOCKET_ENV, MEIVA_HOME_ENV
from meiva import mcps
from meiva.mcps import MCPCallError
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser.mcp_daemon import handle_client
from meiva_meta_harness.desktop.browser.tests.test_browser_mcp_daemon import (
    FakeUpstream,
    new_daemon,
)


class StructuredUpstream(FakeUpstream):
    async def call_tool(self, name: str, args: dict[str, object]) -> types.CallToolResult:
        if name == "evaluate_script":
            return types.CallToolResult(content=[], structured_content={"value": 3})
        return await super().call_tool(name, args)


@asynccontextmanager
async def served_chrome(upstream: FakeUpstream):
    daemon = new_daemon(upstream)
    with tempfile.TemporaryDirectory(prefix="meiva-sdk-", dir="/tmp") as home:
        sock = Path(home) / "chrome.sock"
        server = await asyncio.start_unix_server(
            lambda r, w: handle_client(r, w, [daemon]), path=sock
        )
        env = {
            CHROME_MCP_SOCKET_ENV: str(sock),
            MEIVA_HOME_ENV: home,
            AGENT_ID_ENV: str(agent_uuid(7)),
        }
        try:
            proxy = mcps.direct_desktop_proxy("chrome", env)
            assert proxy is not None
            yield proxy
        finally:
            server.close()
            await server.wait_closed()


async def _call(tool: Callable[[], Callable[..., str]], **args: object) -> str:
    return await asyncio.to_thread(lambda: tool()(**args))


async def test_successful_results_reach_the_sdk_as_text() -> None:
    upstream = FakeUpstream()
    async with served_chrome(upstream) as chrome:
        opened = await _call(lambda: chrome.new_page, url="https://example.com/")
        listed = await _call(lambda: chrome.list_pages)
    assert "https://example.com/" in opened
    assert "https://example.com/" in listed
    assert [name for name, _, _ in upstream.calls].count("new_page") == 1


async def test_error_results_raise_with_the_daemon_message() -> None:
    async with served_chrome(FakeUpstream()) as chrome:
        _ = await _call(lambda: chrome.new_page, url="https://example.com/")
        with pytest.raises(
            MCPCallError, match=r"chrome\.select_page errored: No page with that id"
        ):
            _ = await _call(lambda: chrome.select_page, pageId=99)


async def test_structured_results_are_not_dropped() -> None:
    async with served_chrome(StructuredUpstream()) as chrome:
        _ = await _call(lambda: chrome.new_page, url="https://example.com/")
        with pytest.raises(MCPCallError, match="returned only structuredContent"):
            _ = await _call(lambda: chrome.evaluate_script)
        raw = await asyncio.to_thread(chrome.raw, "evaluate_script")
    assert raw["isError"] is False
    assert raw["structuredContent"] == {"value": 3}
