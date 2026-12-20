from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from meiva.mcps._tools import call_raw, list_tools, resolve_agent_id
from meiva.mcps.tests._mcps_helpers import local_mcp_clients, tool_source
from meiva.mcps.tests.stub_daemon import Respond, StubDaemon, ok_line
from meiva.mcps.tests.stub_daemon import stub_daemon as stub_daemon
from meiva.support.context.identity import AgentIdentity

Start = Callable[[Respond], StubDaemon]


def test_no_identity_has_no_agent() -> None:
    assert resolve_agent_id(None) is None


def test_an_identity_is_its_own_agent_id() -> None:
    assert resolve_agent_id(AgentIdentity(agent_id=4, owns_loop=True)) == 4
    assert resolve_agent_id(AgentIdentity(agent_id=None, owns_loop=True)) is None


def test_every_request_carries_the_context_agent_id(stub_daemon: Start) -> None:
    daemon = stub_daemon(
        lambda request: [
            ok_line(request, {"content": [], "isError": False})
            if request["method"] == "call_tool"
            else ok_line(request, [])
        ]
    )
    source = tool_source(
        local_mcp_clients(Path(daemon.path)),
        identity=AgentIdentity(agent_id=9, owns_loop=False),
    )

    call_raw(source, "example", "side_effect", a=1)
    list_tools(source, "example")
    call_raw(source, "example", "side_effect")

    assert [request["agent_id"] for request in daemon.requests] == [9, 9, 9]


def test_a_process_without_an_identity_sends_no_agent_id(stub_daemon: Start) -> None:
    daemon = stub_daemon(lambda request: [ok_line(request, {"content": [], "isError": False})])
    call_raw(tool_source(local_mcp_clients(Path(daemon.path))), "example", "side_effect")
    assert daemon.requests[0]["agent_id"] is None
