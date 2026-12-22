from __future__ import annotations

import httpx

from ._fakes import (
    OBJ,
    TEST_TOKEN,
    call_tool,
    fixture_agent_uuid,
    init_session,
    issue_oauth_tokens,
    make_unit_app,
)


async def test_self_scoped_tools_require_caller_name_even_after_claim() -> None:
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
            (
                "set_steps",
                {
                    "goal": "Ship phase 1",
                    "steps": [{"title": "Phase 1", "status": "in_progress"}],
                },
            ),
        ):
            unbound = await call_tool(client, 90, tool_name, tool_args, session_hdrs)
            assert unbound["isError"] is True
            assert "ask the user" in str(unbound["content"])

        claimed = await call_tool(
            client,
            91,
            "register_agent",
            {"label": "Temp"},
            session_hdrs,
        )
        assert claimed["isError"] is False
        missing_name = await call_tool(
            client, 92, "set_label", {"label": "Missing name"}, session_hdrs
        )
        assert missing_name["isError"] is True


async def test_invalid_caller_is_refused_without_changing_existing_identity() -> None:
    app, _now, backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session = await init_session(client, hdrs)
        claimed = await call_tool(client, 1, "register_agent", {"label": "Original"}, session)
        uid = str(OBJ.validate_python(claimed["structuredContent"])["uuid"])
        bridge_headers = {**session, "X-Meiva-Agent-UUID": fixture_agent_uuid(1)}
        for args, headers, expected in (
            ({}, bridge_headers, "caller is required"),
            ({"caller": "unclaimed"}, session, "Unknown caller"),
            ({"caller": "another"}, bridge_headers, "disagrees"),
        ):
            payload = {**args, "label": "Changed"}
            refused = await call_tool(client, 2, "set_label", payload, headers)
            assert refused["isError"] is True
            assert expected in str(refused["content"])
            assert "ask the user" in str(refused["content"])
        assert backend.labels[uid] == "Original"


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


async def test_cloud_oauth_is_bound_to_one_provisioned_agent_and_session() -> None:
    app, _now, backend = make_unit_app()
    own = str((await backend.register_agent("Cloud Personal"))["uuid"])
    other = str((await backend.register_agent("Another Agent"))["uuid"])
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        _, access, _, _ = await issue_oauth_tokens(client, own)
        headers = await init_session(client, {"Authorization": f"Bearer {access}"})
        for agent, accepted in ((own, True), (other, False)):
            result = await call_tool(
                client,
                11,
                "send_message",
                {"caller": agent, "to": 405, "content": "Hello"},
                headers,
            )
            assert result["isError"] is not accepted
        assert backend.contacts == [own]
        other_headers = {
            **backend.oauth_headers(other),
            "Mcp-Session-Id": headers["Mcp-Session-Id"],
        }
        assert (
            await client.post(
                "/mcp",
                headers=other_headers,
                json={"jsonrpc": "2.0", "id": 12, "method": "ping"},
            )
        ).status_code == 404


async def test_unbound_oauth_client_isolates_sessions_and_refuses_webhooks() -> None:
    app, _now, backend = make_unit_app()
    agent = str((await backend.register_agent("Target Agent"))["uuid"])
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        _, access_a, _, _ = await issue_oauth_tokens(client)
        _, access_b, _, _ = await issue_oauth_tokens(client)
        headers_a = await init_session(client, {"Authorization": f"Bearer {access_a}"})

        listed = await call_tool(client, 1, "list_agents", {}, headers_a)
        assert listed["isError"] is False

        sched = await call_tool(
            client,
            2,
            "create_schedule",
            {
                "name": "unbound-health",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "message": "Check health",
                "target_agent": 405,
            },
            headers_a,
        )
        assert sched["isError"] is False

        cross_session = await client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {access_b}",
                "Mcp-Session-Id": headers_a["Mcp-Session-Id"],
            },
            json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
        )
        assert cross_session.status_code == 404

        sub_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "events/subscribe",
                "params": {
                    "name": "inbox.message_received",
                    "arguments": {"agent_uuid": agent},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://hooks.example.com/cb",
                        "secret": "whsec_" + ("A" * 44),
                    },
                },
            },
            headers=headers_a,
        )
        sub_body = OBJ.validate_python(sub_resp.json())
        assert "error" in sub_body
        assert "wakeable OAuth client" in str(sub_body["error"])

        sse = await client.get("/mcp", headers=headers_a)
        assert sse.status_code == 400


async def test_sse_requires_one_explicit_identity() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        s1 = await init_session(client, hdrs)
        agy = await call_tool(
            client,
            20,
            "register_agent",
            {"label": "AGY Worker"},
            s1,
        )
        assert agy["isError"] is False
        agy_uuid = str(OBJ.validate_python(agy["structuredContent"])["uuid"])

        s2 = await init_session(client, hdrs)
        gpt = await call_tool(
            client,
            21,
            "register_agent",
            {"label": "GPT Worker"},
            s2,
        )
        assert gpt["isError"] is False
        gpt_uuid = str(OBJ.validate_python(gpt["structuredContent"])["uuid"])

        missing_sse = await client.get("/mcp", headers=s1)
        assert missing_sse.status_code == 400
        bridge_headers = {**s1, "X-Meiva-Agent-UUID": agy_uuid}
        denied_sse = await client.get(f"/mcp?agent_uuid={gpt_uuid}", headers=bridge_headers)
        assert denied_sse.status_code == 403
        # Arbitrary non-inbox event subscriptions are rejected.
        bad_sub = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 23,
                "method": "events/subscribe",
                "params": {
                    "name": "agent.status_changed",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://chatgpt.com/hook",
                        "secret": "whsec_" + ("A" * 44),
                    },
                },
            },
            headers=s1,
        )
        assert "error" in bad_sub.json()
