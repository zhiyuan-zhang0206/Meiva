from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from base.tests.agent_ids import agent_uuid
from meiva.mcps._tools import call_raw, list_tools
from meiva.mcps.tests._mcps_helpers import local_mcp_clients, tool_source
from meiva.mcps.tests.stub_daemon import Respond, StubDaemon, ok_line
from meiva.mcps.tests.stub_daemon import stub_daemon as stub_daemon
from meiva.support.context.tests.agents import fixture_identity

Start = Callable[[Respond], StubDaemon]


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
        identity=fixture_identity(9, owns_loop=False),
    )

    call_raw(source, "example", "side_effect", a=1)
    list_tools(source, "example")
    call_raw(source, "example", "side_effect")

    assert [request["agent_id"] for request in daemon.requests] == [str(agent_uuid(9))] * 3
