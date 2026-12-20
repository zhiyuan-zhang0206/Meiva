# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path

from meiva_meta_harness.desktop.browser.routing.mcp_socket_bridge import LINE_LIMIT, SocketLink

RPC_TIMEOUT_S = 180.0


async def call_browser_socket(
    path: Path, request: dict[str, object], *, timeout_s: float = RPC_TIMEOUT_S
) -> object:
    async with asyncio.timeout(timeout_s):
        reader, writer = await asyncio.open_unix_connection(path, limit=LINE_LIMIT)
        link = SocketLink(
            reader,
            writer,
            service_label="browser-mcp",
            timeout_reader=lambda: timeout_s,
            extra_fields={},
        )
        try:
            return await link.request(request)
        finally:
            link.close()
            with suppress(OSError):
                await writer.wait_closed()
