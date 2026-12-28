# meiva:note
# The MCP schema has optional members, not nullable ones, and Claude Code refuses a result with a
# `null` in one of them. The bridge passes on what the daemon writes, so these tests read the
# daemon's own lines.
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from mcp import types

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser.mcp_daemon import handle_client
from meiva_meta_harness.desktop.browser.tests.test_browser_mcp_daemon import (
    FakeUpstream,
    new_daemon,
)

_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"limit": {"type": ["number", "null"], "default": None}},
}


class _Upstream(FakeUpstream):
    async def list_tools(self) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[types.Tool(name="read_limit", input_schema=_SCHEMA)])

    async def call_tool(self, name: str, args: dict[str, object]) -> types.CallToolResult:
        if name == "read_limit":
            image = types.ImageContent(type="image", data="aGk=", mime_type="image/png")
            return types.CallToolResult(content=[image], structured_content={"limit": None})
        return await super().call_tool(name, args)


async def _answers(*requests: dict[str, object]) -> list[object]:
    """The `result` of each request, in the daemon's JSON."""
    daemon = new_daemon(_Upstream())
    with tempfile.TemporaryDirectory(prefix="meiva-null-", dir="/tmp") as home:
        sock = Path(home) / "chrome.sock"
        server = await asyncio.start_unix_server(
            lambda r, w: handle_client(r, w, [daemon]), path=sock
        )
        reader, writer = await asyncio.open_unix_connection(sock)
        results: list[object] = []
        try:
            for number, request in enumerate(requests):
                writer.write((json.dumps({"id": number, **request}) + "\n").encode())
                reply = object_of(json.loads, await reader.readline())
                assert is_object_dict(reply) and reply["ok"] is True, reply
                results.append(reply["result"])
        finally:
            writer.close()
            await writer.wait_closed()
            server.close()
            await server.wait_closed()
        return results


def _call(tool: str, **args: object) -> dict[str, object]:
    return {"method": "call_tool", "tool": tool, "args": args, "agent_id": str(agent_uuid(7))}


def _null_members(value: object) -> list[str]:
    assert is_object_dict(value)
    return [key for key, member in value.items() if member is None]


async def test_no_listed_tool_has_a_null_member() -> None:
    [tools] = await _answers({"method": "list_tools"})
    assert is_object_list(tools)
    listed = {str(tool["name"]): tool for tool in tools if is_object_dict(tool)}
    assert listed.keys() == {"read_limit", "renew_page"}
    assert {name: _null_members(tool) for name, tool in listed.items()} == {
        "read_limit": [],
        "renew_page": [],
    }
    # A null inside the tool's own schema means something and stays.
    schema = listed["read_limit"]["inputSchema"]
    assert is_object_dict(schema) and is_object_dict(schema["properties"])
    assert schema["properties"]["limit"] == {"type": ["number", "null"], "default": None}


async def test_no_call_result_has_a_null_member() -> None:
    opened, failed, read = await _answers(
        _call("new_page", url="https://example.com/"),
        _call("select_page", pageId=99),
        _call("read_limit"),
    )
    for result in (opened, failed, read):
        assert _null_members(result) == []
        assert is_object_dict(result) and is_object_list(result["content"])
        assert [_null_members(block) for block in result["content"]] == [[]]
    # A null inside the tool's own data means something and stays.
    assert is_object_dict(read) and read["structuredContent"] == {"limit": None}
