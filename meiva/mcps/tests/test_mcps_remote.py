# meiva:note
# meiva.mcps remote client and proxy detail: the Unix-socket client against a real stub daemon (`stub_daemon.py`), the display-only tool signatures, and the guarantee that a missing daemon never starts a local server. Split from meiva/mcps/tests/test_mcps.py.
import inspect
import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

import meiva.mcps as mcps_mod
import meiva.mcps._remote as remote_mod
from base.clock import SYSTEM_TIMERS
from base.host.net.mcp.desktop.tests.line_streams import short_dir as short_dir
from meiva.mcps._tools import ServerProxy, call_raw, schema_to_signature
from meiva.mcps.tests._mcps_helpers import (
    canned_daemon,
    local_mcp_clients,
    stored_tools,
    tool_source,
    tool_wire,
)
from meiva.mcps.tests._mcps_helpers import machine_config as machine_config
from meiva.mcps.tests.stub_daemon import (
    CLOSE,
    Respond,
    StubDaemon,
    error_line,
    line,
    ok_line,
)
from meiva.mcps.tests.stub_daemon import stub_daemon as stub_daemon
from meiva.support.context.tests.agents import agent_uuid

Start = Callable[[Respond], StubDaemon]


def answering(result: object) -> Respond:
    return lambda request: [ok_line(request, result)]


# meiva:note
# A stream of foreign-id lines never extends the budget: the matching line never arrives, and the
# request ends with the timeout rather than with the stream's end.
def test_foreign_responses_do_not_reset_the_request_deadline(stub_daemon: Start) -> None:
    def foreign_stream(request: dict[str, object]) -> list[bytes | float]:
        steps: list[bytes | float] = []
        for i in range(60):
            steps += [line({"id": 9000 + i, "ok": True, "result": []}), 0.05]
        return steps

    client = remote_mod.RemoteMCPClient(stub_daemon(foreign_stream).path, timers=SYSTEM_TIMERS)
    with pytest.raises(mcps_mod.MCPConnectError, match="timeout"):
        client.list_tools("srv", timeout_seconds=0.3, agent_id=None)


def test_list_tools_roundtrip(stub_daemon: Start) -> None:
    daemon = stub_daemon(
        answering([{"name": "t1", "description": "d1", "input_schema": {"type": "object"}}])
    )
    client = remote_mod.RemoteMCPClient(daemon.path, timers=SYSTEM_TIMERS)

    tools = client.list_tools("srv", timeout_seconds=5.0, agent_id=agent_uuid(7))

    assert tools == [{"name": "t1", "description": "d1", "input_schema": {"type": "object"}}]
    [request] = daemon.requests
    assert request == {
        "id": 1,
        "method": "list_tools",
        "params": {"server": "srv"},
        "agent_id": str(agent_uuid(7)),
    }


def test_call_tool_roundtrip(stub_daemon: Start) -> None:
    result: dict[str, object] = {"content": [], "isError": False, "structuredContent": None}
    daemon = stub_daemon(answering(result))
    client = remote_mod.RemoteMCPClient(daemon.path, timers=SYSTEM_TIMERS)

    out = client.call_tool("srv", "tool_x", {"k": "v"}, timeout_seconds=5.0, agent_id=None)

    assert out == result
    [request] = daemon.requests
    assert request["method"] == "call_tool"
    assert request["params"] == {"server": "srv", "tool": "tool_x", "args": {"k": "v"}}
    assert request["agent_id"] is None


# meiva:note
# `ok: False` is a cleanly-consumed response: MCPCallError with the error text, and the stream stays
# aligned, so the next request reuses the connection.
def test_error_response_raises_and_keeps_the_connection(stub_daemon: Start) -> None:
    replies = iter([False, True])

    def respond(request: dict[str, object]) -> list[bytes]:
        if next(replies):
            return [ok_line(request, [])]
        return [error_line(request, "permission denied")]

    daemon = stub_daemon(respond)
    client = remote_mod.RemoteMCPClient(daemon.path, timers=SYSTEM_TIMERS)
    with pytest.raises(mcps_mod.MCPCallError, match="permission denied"):
        client.list_tools("srv", timeout_seconds=5.0, agent_id=None)
    assert client.list_tools("srv", timeout_seconds=5.0, agent_id=None) == []
    assert daemon.connections == 1


# meiva:note
# EOF mid-request leaves the stream ambiguous: the socket is dropped, so the next request dials a
# fresh connection.
def test_connection_closed_raises_and_the_next_request_reconnects(stub_daemon: Start) -> None:
    closes = iter([True, False])

    def respond(request: dict[str, object]) -> list[object]:
        return [CLOSE] if next(closes) else [ok_line(request, [])]

    daemon = stub_daemon(respond)
    client = remote_mod.RemoteMCPClient(daemon.path, timers=SYSTEM_TIMERS)
    with pytest.raises(mcps_mod.MCPConnectError, match="connection closed"):
        client.list_tools("srv", timeout_seconds=5.0, agent_id=None)
    assert client.list_tools("srv", timeout_seconds=5.0, agent_id=None) == []
    assert daemon.connections == 2


# meiva:note
# A request-timeout leaves the stream ambiguous: the daemon may still be processing and its response
# may arrive later. Closing the socket means the next request reconnects fresh, and a late response
# can never be consumed by it (the cross-talk enabler).
def test_timeout_drops_the_socket_so_a_late_reply_cannot_reach_the_next_request(
    stub_daemon: Start,
) -> None:
    delays = iter([0.4, 0.0])

    def respond(request: dict[str, object]) -> list[bytes | float]:
        return [next(delays), ok_line(request, [{"name": f"late-{request['id']}"}])]

    daemon = stub_daemon(respond)
    client = remote_mod.RemoteMCPClient(daemon.path, timers=SYSTEM_TIMERS)
    with pytest.raises(mcps_mod.MCPConnectError, match="timeout"):
        client.list_tools("srv", timeout_seconds=0.1, agent_id=None)
    tools = client.list_tools("srv", timeout_seconds=5.0, agent_id=None)
    assert [t["name"] for t in tools] == ["late-2"]
    assert daemon.connections == 2


# meiva:note
# The response arrives in two parts (TCP-style): concatenated until the newline, then parsed.
def test_chunked_response_is_accumulated_until_the_newline(stub_daemon: Start) -> None:
    payload = line({"id": 1, "ok": True, "result": []})
    daemon = stub_daemon(lambda _request: [payload[:10], 0.05, payload[10:]])
    client = remote_mod.RemoteMCPClient(daemon.path, timers=SYSTEM_TIMERS)
    assert client.list_tools("srv", timeout_seconds=5.0, agent_id=None) == []


# meiva:note
# Both foreign-line classes in one burst before the matching response.
def test_stale_response_and_notification_together_are_skipped(stub_daemon: Start) -> None:
    daemon = stub_daemon(
        lambda request: [
            line({"id": 7, "ok": True, "result": "very stale"})
            + line({"method": "notifications/progress", "params": {}})
            + ok_line(request, {"marker": "mine"})
        ]
    )
    client = remote_mod.RemoteMCPClient(daemon.path, timers=SYSTEM_TIMERS)
    assert client.call_tool("srv", "t", {}, timeout_seconds=5.0, agent_id=None) == {
        "marker": "mine"
    }


# meiva:note
# A truncated / garbage line is a stream-integrity failure: MCPConnectError (discovery may use
# cached metadata) and the socket is closed for a fresh reconnect.
def test_malformed_response_line_raises_and_the_next_request_reconnects(
    stub_daemon: Start,
) -> None:
    garbage = iter([True, False])

    def respond(request: dict[str, object]) -> list[bytes]:
        return [b"not json at all\n"] if next(garbage) else [ok_line(request, [])]

    daemon = stub_daemon(respond)
    client = remote_mod.RemoteMCPClient(daemon.path, timers=SYSTEM_TIMERS)
    with pytest.raises(mcps_mod.MCPConnectError, match="malformed"):
        client.list_tools("srv", timeout_seconds=5.0, agent_id=None)
    assert client.list_tools("srv", timeout_seconds=5.0, agent_id=None) == []
    assert daemon.connections == 2


# meiva:note
# After a call is sent, a lost reply is UNKNOWN: it is never replayed.
def test_a_failed_tool_call_reports_an_unknown_result(stub_daemon: Start) -> None:
    daemon = stub_daemon(lambda _request: [CLOSE])
    client = remote_mod.RemoteMCPClient(daemon.path, timers=SYSTEM_TIMERS)
    with pytest.raises(mcps_mod.MCPCallError, match="result unknown"):
        client.call_tool("srv", "charge", {}, timeout_seconds=5.0, agent_id=None)
    assert len(daemon.requests) == 1


def test_proxy_all_prefers_disk_cache(tmp_path: Path) -> None:
    """`__all_for_meiva__` hits the cache then stops - it must not ask the daemon (server startup is
    expensive)."""
    cached: list[mcps_mod.ToolInfo] = [
        {"name": "alpha", "description": "", "input_schema": {}},
        {"name": "beta", "description": "", "input_schema": {}},
    ]
    # meiva:note
    # No daemon listens here: asking it would fail instead of answering from the cache.
    unreachable = local_mcp_clients(tmp_path / "absent.sock")
    proxy = ServerProxy(
        "fs", tool_source(unreachable, cache=stored_tools(tmp_path / "cache", cached))
    )
    assert proxy.__all_for_meiva__ == ["alpha", "beta"]


def test_schema_to_signature_none_for_python_keyword_name() -> None:
    """Parameter name collides with Python keyword (`from`) → fallback (.isidentifier() returns True for keywords)."""
    assert schema_to_signature({"properties": {"from": {"type": "string"}}}) is None


def test_tool_signature_shows_real_params_for_mcp_tool(stub_daemon: Start) -> None:
    """An MCP tool callable carries its real parameter names, not (**kwargs: Any)."""
    schema = {
        "properties": {"url": {"type": "string"}, "timeout": {"type": "integer"}},
        "required": ["url"],
    }
    _, remote = canned_daemon(stub_daemon, tools=[tool_wire("navigate", schema=schema)])
    rendered = str(inspect.signature(ServerProxy("chrome", tool_source(remote)).navigate))
    assert "url: str" in rendered
    assert "timeout: int" in rendered
    assert "**kwargs" not in rendered


def test_missing_daemon_never_starts_a_local_server(
    machine_config: Path, tmp_path: Path, short_dir: Path
) -> None:
    marker = tmp_path / "local-server-started"
    machine_config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "effect": {
                        "command": sys.executable,
                        "args": ["-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
                    }
                }
            }
        )
    )
    clients = local_mcp_clients(short_dir / "absent.sock", 0.1)
    try:
        with pytest.raises(mcps_mod.MCPConnectError, match="the MCP daemon is not running"):
            call_raw(tool_source(clients, timeout_seconds=0.1), "effect", "run")
        assert not marker.exists()
    finally:
        clients.close()
