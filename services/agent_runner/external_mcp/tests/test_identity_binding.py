from __future__ import annotations

import httpx

from ._fakes import OBJ, TEST_TOKEN, call_tool, init_session, issue_oauth_tokens, make_unit_app


async def test_self_scoped_tools_fail_fast_when_unbound_and_after_close_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await init_session(client, hdrs)
        for tool_name, tool_args in (
            ("set_label", {"label": "Unbound"}),
            ("get_inbox", {}),
            ("ack_inbox", {"inbox_ids": [1]}),
            ("display_to_user", {"content": "Hello"}),
            ("ask", {"questions": [{"title": "Proceed?"}]}),
            ("close_question", {"question_id": 1}),
            ("list_open_questions", {}),
            ("set_steps", {"steps": [{"title": "Phase 1", "status": "in_progress"}]}),
            (
                "report_work_steps",
                {
                    "turn_key": "t1",
                    "steps": [{"item_id": "1", "kind": "agent_reasoning", "payload": "x"}],
                },
            ),
        ):
            unbound = await call_tool(client, 90, tool_name, tool_args, session_hdrs)
            assert unbound["isError"] is True
            assert "claim_identity" in str(unbound["content"])

        claimed = await call_tool(
            client,
            91,
            "claim_identity",
            {"client_name": "temp-agent", "label": "Temp"},
            session_hdrs,
        )
        assert claimed["isError"] is False
        _ = await client.delete("/mcp", headers=session_hdrs)
        after_close = await call_tool(
            client, 92, "set_label", {"label": "After Close"}, session_hdrs
        )
        assert after_close["isError"] is True


async def test_mcp_initialize_protocol_version_negotiation_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        init_2025_06 = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 98,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            headers=hdrs,
        )
        assert OBJ.validate_python(init_2025_06.json()["result"])["protocolVersion"] == "2025-06-18"
        init_fallback = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "initialize",
                "params": {"protocolVersion": "2024-01-01"},
            },
            headers=hdrs,
        )
        assert (
            OBJ.validate_python(init_fallback.json()["result"])["protocolVersion"] == "2025-03-26"
        )


async def test_oauth_principal_persists_across_mcp_sessions_unit() -> None:
    app, _now, _backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        _, access, _, _ = await issue_oauth_tokens(client)
        oauth_s1 = await init_session(client, {"Authorization": f"Bearer {access}"})
        claimed = await call_tool(
            client,
            10,
            "claim_identity",
            {"client_name": "duet-oauth", "label": "Duet OAuth"},
            oauth_s1,
        )
        assert claimed["isError"] is False
        claimed_uuid = str(OBJ.validate_python(claimed["structuredContent"])["uuid"])

        oauth_s2 = await init_session(client, {"Authorization": f"Bearer {access}"})
        assert oauth_s2["Mcp-Session-Id"] != oauth_s1["Mcp-Session-Id"]
        rebound = await call_tool(client, 11, "set_label", {"label": "Duet Reconnected"}, oauth_s2)
        assert rebound["isError"] is False
        assert OBJ.validate_python(rebound["structuredContent"])["agent_uuid"] == claimed_uuid
