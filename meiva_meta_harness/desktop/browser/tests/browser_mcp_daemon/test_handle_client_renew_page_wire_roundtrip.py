from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from uuid import uuid4

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser.mcp_daemon import ChromeMcpDaemon, handle_client
from meiva_meta_harness.desktop.browser.tests.test_browser_mcp_daemon import (
    FakeUpstream,
    new_daemon,
)


async def test_handle_client_renew_page_wire_roundtrip() -> None:
    import contextlib

    up = FakeUpstream()
    daemon_ref: list[ChromeMcpDaemon | None] = [new_daemon(up)]
    sock_path = Path(tempfile.gettempdir()) / f"meiva-bmd-{uuid4().hex}.sock"
    server = await asyncio.start_unix_server(
        lambda r, w: handle_client(r, w, daemon_ref), path=sock_path
    )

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

    try:
        opened = await roundtrip(
            {
                "id": 1,
                "method": "call_tool",
                "tool": "new_page",
                "args": {"url": "x"},
                "agent_id": str(agent_uuid(7)),
            }
        )
        assert opened["ok"] is True
        renewed = await roundtrip(
            {
                "id": 1,
                "method": "call_tool",
                "tool": "renew_page",
                "args": {"ttl": 120},
                "agent_id": str(agent_uuid(7)),
            }
        )
        assert renewed["ok"] is True
        result = renewed["result"]
        assert is_object_dict(result)
        assert result["isError"] is False
        content = result["content"]
        assert is_object_list(content)
        first = content[0]
        assert is_object_dict(first)
        text = first["text"]
        assert isinstance(text, str)
        assert "renewed" in text
    finally:
        server.close()
        await server.wait_closed()
        sock_path.unlink(missing_ok=True)
