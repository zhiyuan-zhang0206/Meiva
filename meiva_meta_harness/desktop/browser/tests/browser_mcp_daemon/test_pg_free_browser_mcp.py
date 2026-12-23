from __future__ import annotations

import asyncio
import json
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest
from mcp import ClientSession, types

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.host.env.agent_env import CHROME_MCP_SOCKET_ENV
from meiva_meta_harness.desktop.browser import daemon as browser_daemon
from meiva_meta_harness.desktop.browser import mcp_daemon, mcp_wrapper
from meiva_meta_harness.desktop.browser.tests.fake_browser import serve_with_upstream


def test_browser_daemon_parse_args_supports_home_cdp_port_and_profile(tmp_path: Path) -> None:
    home = tmp_path / "node"
    profile = tmp_path / "custom-profile"
    args = browser_daemon.parse_args(
        [
            "--meiva-home",
            str(home),
            "--cdp-port",
            "9333",
            "--chrome-profile",
            str(profile),
            "--machine-name",
            "desk",
        ]
    )
    assert args.home == home
    assert args.cdp_port == 9333
    assert args.chrome_profile == profile
    assert args.launch.name == "desk"


def test_browser_mcp_daemon_parse_args_supports_home_and_cdp_port(tmp_path: Path) -> None:
    home = tmp_path / "node"
    args = mcp_daemon.parse_args(
        ["--meiva-home", str(home), "--cdp-port", "9444", "--machine-name", "desk"]
    )
    assert args.home == home
    assert args.cdp_port == 9444


@pytest.mark.asyncio
async def test_pg_free_browser_mcp_serves_unix_socket_without_gateway() -> None:
    with tempfile.TemporaryDirectory(prefix="mh-b-", dir="/tmp") as td:
        home = Path(td)
        cdp_port = 9555
        stop = asyncio.Event()
        clock = Clock(
            ClockConfig(timezone="UTC", authoritative_timezone="UTC"),
            timers=SYSTEM_TIMERS,
            now=lambda: datetime(2026, 12, 14, tzinfo=UTC),
        )

        upstream = AsyncMock(spec=ClientSession)
        upstream.list_tools = AsyncMock(
            return_value=types.ListToolsResult(
                tools=[
                    types.Tool(
                        name="list_pages",
                        description="List open pages",
                        input_schema={"type": "object", "properties": {}},
                    )
                ]
            )
        )
        upstream.call_tool = AsyncMock(
            return_value=types.CallToolResult(
                content=[types.TextContent(type="text", text="0: https://example.com [selected]")]
            )
        )

        task = asyncio.create_task(
            serve_with_upstream(
                home=home,
                browser_cdp_port=cdp_port,
                stop=stop,
                upstream=upstream,
                current_stack=None,
                clock=clock,
            )
        )
        sock = home / "run" / f"chrome-mcp.{cdp_port}.sock"
        try:
            for _ in range(100):
                if sock.exists():
                    break
                await asyncio.sleep(0.02)
            assert sock.exists()
            reader, writer = await asyncio.open_unix_connection(path=str(sock))
            try:
                writer.write((json.dumps({"id": 1, "method": "list_tools"}) + "\n").encode())
                await writer.drain()
                resp = cast(dict[str, object], json.loads(await reader.readline()))
                assert resp["ok"] is True
                tools = cast(list[dict[str, object]], resp["result"])
                names = {t["name"] for t in tools}
                assert "list_pages" in names
                assert "renew_page" in names

                writer.write(
                    (
                        json.dumps(
                            {
                                "id": 2,
                                "method": "call_tool",
                                "tool": "list_pages",
                                "args": {},
                                "agent_id": "01900000-0000-7000-8000-000000000077",
                            }
                        )
                        + "\n"
                    ).encode()
                )
                await writer.drain()
                call_resp = cast(dict[str, object], json.loads(await reader.readline()))
                assert call_resp["ok"] is True
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()

            resolved = mcp_wrapper.direct_socket_path(
                mcp_wrapper.parse_args([]), {CHROME_MCP_SOCKET_ENV: str(sock)}
            )
            assert resolved == sock
            link = mcp_wrapper.ReconnectingSocketLink(socket_path=sock, timeout_reader=lambda: 5.0)
            try:
                listed = await link.request({"method": "list_tools"})
                assert isinstance(listed, list)
            finally:
                link.close()
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=5.0)
