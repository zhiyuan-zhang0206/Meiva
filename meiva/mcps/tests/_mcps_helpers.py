# meiva:note
# Shared fixtures and builders for the meiva.mcps test files. Tool sources run over a real stub daemon socket (`stub_daemon.py`); the wire builders below shape what that daemon answers.
from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.clock import SYSTEM_TIMERS, Timers
from base.host.boundary.json_values import is_object_dict
from base.host.net.mcp.transport import ToolInfo
from meiva.mcps._tools import DiskCache, ToolSource
from meiva.mcps.clients import McpClients
from meiva.mcps.tests.stub_daemon import Respond, StubDaemon, ok_line


# meiva:note
# This test's own MCP clients (a daemon client per test) for the daemon socket at `socket_path`.
def local_mcp_clients(
    socket_path: Path, timeout_seconds: float = 15.0, *, timers: Timers = SYSTEM_TIMERS
) -> McpClients:
    return McpClients(socket_path, timeout_seconds, timers=timers)


# meiva:note
# A tool cache already holding `tools` for server "fs" (and any other server a test names with
# `server`), in a real cache directory.
def stored_tools(directory: Path, tools: list[ToolInfo], server: str = "fs") -> DiskCache:
    cache = DiskCache(directory)
    cache.write(server, tools)
    return cache


# meiva:note
# A source over the given daemon clients: its cache is a real directory next to the socket the
# clients dial (empty unless a test passes a stored one), no identity unless `identity` is.
def tool_source(
    remote: McpClients,
    *,
    timeout_seconds: float = 5.0,
    cache: DiskCache | None = None,
    identity: AgentIdentity | None = None,
) -> ToolSource:
    return ToolSource(
        remote=remote,
        timeout_seconds=timeout_seconds,
        cache=cache if cache is not None else DiskCache(remote.socket_path.parent / "mcp_cache"),
        identity=identity,
    )


# meiva:note
# The machine-level `mcp.json` of this test's own home; nothing is written to it yet.
@pytest.fixture
def machine_config(unit_home: Path) -> Path:
    return unit_home / "mcp.json"


# meiva:note
# One tool as the daemon lists it.
def tool_wire(
    name: str, description: str = "", schema: Mapping[str, object] | None = None
) -> ToolInfo:
    return {
        "name": name,
        "description": description,
        "input_schema": dict(schema) if schema is not None else {},
    }


# meiva:note
# A tool result of text blocks, as the daemon sends it.
def text_result(
    *texts: str, is_error: bool = False, structured: Mapping[str, object] | None = None
) -> dict[str, object]:
    return {
        "content": [{"type": "text", "text": text} for text in texts],
        "isError": is_error,
        "structuredContent": dict(structured) if structured is not None else None,
    }


# meiva:note
# A tool result with an image block after any text blocks.
def image_result(
    b64: str, *texts: str, structured: Mapping[str, object] | None = None
) -> dict[str, object]:
    content: list[dict[str, object]] = [{"type": "text", "text": text} for text in texts]
    content.append({"type": "image", "data": b64, "mimeType": "image/png"})
    return {
        "content": content,
        "isError": False,
        "structuredContent": dict(structured) if structured is not None else None,
    }


# meiva:note
# A stub daemon listing `tools` and answering each `call_tool` with `results[tool]`, with the production clients dialing it.
def canned_daemon(
    start: Callable[[Respond], StubDaemon],
    *,
    tools: list[ToolInfo] | None = None,
    results: Mapping[str, Mapping[str, object]] | None = None,
) -> tuple[StubDaemon, McpClients]:
    listed = tools or []
    answers = dict(results) if results is not None else {}

    def respond(request: dict[str, object]) -> list[bytes]:
        if request["method"] == "list_tools":
            return [ok_line(request, listed)]
        params = request["params"]
        assert is_object_dict(params)
        tool = params["tool"]
        assert isinstance(tool, str)
        return [ok_line(request, answers[tool])]

    daemon = start(respond)
    return daemon, local_mcp_clients(Path(daemon.path))
