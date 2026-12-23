from __future__ import annotations

import httpx

from ._fakes import OBJ, TEST_TOKEN, call_tool, fixture_agent_uuid, init_session, make_unit_app


async def test_peer_tool_strict_schemas_reject_invalid_arguments_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await init_session(client, hdrs)
        for name, arguments in (
            ("send_message", {"caller": "u-305", "to": 305}),
            ("send_message", {"caller": "u-305", "to": True, "content": "hi"}),
            (
                "send_message",
                {"caller": "u-305", "to": 305, "content": "hi", "delivery": "later"},
            ),
            ("send_message", {"caller": "u-305", "to": 305, "content": "hi", "extra": True}),
            ("spawn_agent", {"caller": "u-305", "model": "m"}),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": None}),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": ""}),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": "   "}),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": "a\nb"}),
            (
                "spawn_agent",
                {"caller": "u-305", "model": "m", "label": "worker", "harness": "bogus"},
            ),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": "worker", "extra": True}),
            ("interrupt_agent", {}),
            ("interrupt_agent", {"agent": 305, "message": 1}),
            ("interrupt_agent", {"agent": 305, "extra": True}),
        ):
            rejected = await call_tool(client, 16, name, arguments, session_hdrs)
            assert rejected["isError"] is True, (name, arguments)


async def test_peer_tool_send_message_schema_exposes_delivery_choice_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await init_session(client, hdrs)
        response = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=session_hdrs,
        )
        assert response.status_code == 200
        tools = {str(tool["name"]): tool for tool in response.json()["result"]["tools"]}
        schema = OBJ.validate_python(tools["send_message"]["inputSchema"])
        properties = OBJ.validate_python(schema["properties"])
        delivery = OBJ.validate_python(properties["delivery"])
        assert delivery["default"] is None
        defs = OBJ.validate_python(schema["$defs"])
        assert OBJ.validate_python(defs["InboxDelivery"])["enum"] == ["steer", "queue"]


async def test_peer_tool_results_use_the_strict_contract_shapes_unit() -> None:
    app, _now, backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await init_session(client, hdrs)
        _ = await backend.provision_agent("Spawner")
        spawned = await call_tool(
            client,
            2,
            "spawn_agent",
            {"caller": fixture_agent_uuid(1), "model": "gemini-4-hydrogen", "label": "worker"},
            session_hdrs,
        )
        assert OBJ.validate_python(spawned["structuredContent"]) == {
            "alias": 306,
            "uuid": "u-406",
            "harness": "antigravity",
            "model": "gemini-4-hydrogen",
            "machine": "mini",
        }
        sent = await call_tool(
            client,
            3,
            "send_message",
            {"caller": fixture_agent_uuid(1), "to": 305, "content": "ping"},
            session_hdrs,
        )
        assert sent["structuredContent"] == {"result": "delivered"}
        interrupted = await call_tool(
            client,
            4,
            "interrupt_agent",
            {"agent": 305, "message": "stop"},
            session_hdrs,
        )
        assert OBJ.validate_python(interrupted["structuredContent"]) == {
            "uuid": "u-305",
            "alias": 305,
            "label": "Lead",
            "interrupted": True,
            "inbox_id": 1,
        }
        assert backend.peer_calls[0][0] == "spawn_agent"
