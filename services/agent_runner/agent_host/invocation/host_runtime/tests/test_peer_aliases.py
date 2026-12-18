from pathlib import Path

from base.cluster.authority.peer_contract.tests.signing import AGENT

from .test_external_mcp_bridge import (
    browser_client,
    mcp_client,
    setup_bridge_app,
    tool_call,
    ui_req,
)


async def test_mcp_resolves_string_and_integer_aliases(tmp_path: Path) -> None:
    app, bridge, _ = setup_bridge_app(tmp_path)
    external = await bridge.register_agent("External peer")
    async with mcp_client(app) as client:
        for alias, uuid in ((405, str(AGENT)), (external["alias"], external["uuid"])):
            status = await tool_call(client, "get_status", {"agent": str(alias)})
            assert status["uuid"] == uuid
            assert status == await tool_call(client, "get_status", {"agent": alias})
            assert status == await tool_call(
                client, "get_status", {"agent": str(uuid).replace("-", "")}
            )
        sent = await tool_call(
            client,
            "send_message",
            {"caller": str(AGENT), "to": str(external["alias"]), "content": "Hello peer"},
        )
        assert sent["uuid"] == external["uuid"] and sent["delivered"] is True
        message = await tool_call(client, "get_last_message", {"agent": str(external["alias"])})
        assert message["uuid"] == external["uuid"]


async def test_mcp_spawn_and_schedule_apply_target_rules_after_alias_resolution(
    tmp_path: Path,
) -> None:
    app, bridge, registrations = setup_bridge_app(tmp_path)
    external = await bridge.register_agent("External peer")
    async with mcp_client(app) as client:
        fork = {"caller": external["uuid"], "model": "gemini-4-hydrogen", "fork_from": "405"}
        _ = await tool_call(client, "spawn_agent", fork)
        facts = registrations[0].managed_birth
        assert facts is not None and facts.parent == AGENT
        alias = str(external["alias"])
        refused = await tool_call(
            client, "spawn_agent", {**fork, "fork_from": alias}, expect_error=True
        )
        assert "does not support forking" in str(refused["content"])
        schedule = {
            "name": "Ping",
            "trigger_kind": "every",
            "interval_seconds": 60,
            "message": "Tick",
        }
        refused = await tool_call(
            client, "create_schedule", {**schedule, "target_agent": alias}, expect_error=True
        )
        assert "cannot be the target of a schedule" in str(refused["content"])


async def test_mcp_and_operator_refuse_ambiguous_and_unknown_aliases(tmp_path: Path) -> None:
    app, bridge, _ = setup_bridge_app(tmp_path)
    row = await bridge.register_agent("Alias collision")
    with bridge.open_db() as conn:
        _ = conn.execute("UPDATE external_agents SET alias = 405 WHERE uuid = ?", (row["uuid"],))
    async with mcp_client(app) as mcp, browser_client(bridge) as ui:
        for target in (405, "405"):
            error = await tool_call(mcp, "get_status", {"agent": target}, expect_error=True)
            text = str(error["content"])
            assert str(AGENT) in text and str(row["uuid"]) in text
        collision = await ui_req(ui, "GET", "/api/agents/405/timeline", expected=409)
        assert collision["code"] == "ambiguous_alias"
        assert str(AGENT) in str(collision["error"]) and str(row["uuid"]) in str(collision["error"])
        unknown = await tool_call(mcp, "get_status", {"agent": "406"}, expect_error=True)
        assert "Unknown agent: 406" in str(unknown["content"])
        _ = await ui_req(ui, "GET", "/api/agents/406/timeline", expected=404)
