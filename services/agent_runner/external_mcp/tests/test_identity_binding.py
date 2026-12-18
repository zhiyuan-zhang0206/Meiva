from __future__ import annotations

import httpx

from ._fakes import OBJ, TEST_TOKEN, call_tool, init_session, issue_oauth_tokens, make_unit_app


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
            ("set_steps", {"steps": [{"title": "Phase 1", "status": "in_progress"}]}),
            (
                "report_work_steps",
                {
                    "turn_key": "t1",
                    "steps": [{"item_id": "1", "kind": "agent_reasoning", "payload": "x"}],
                },
            ),
            ("report_runtime_state", {"status": "running"}),
        ):
            unbound = await call_tool(client, 90, tool_name, tool_args, session_hdrs)
            assert unbound["isError"] is True
            assert "register_agent" in str(unbound["content"])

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
        bridge_headers = {**session, "X-Meiva-Agent-UUID": "u-1"}
        for args, headers, expected in (
            ({}, bridge_headers, "caller is required"),
            ({"caller": "unclaimed"}, session, "Unknown caller"),
            ({"caller": "another"}, bridge_headers, "disagrees"),
        ):
            payload = {**args, "label": "Changed"}
            refused = await call_tool(client, 2, "set_label", payload, headers)
            assert refused["isError"] is True
            assert expected in str(refused["content"])
            assert "register_agent" in str(refused["content"])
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


async def test_shared_oauth_uses_explicit_conversation_identity() -> None:
    app, _now, backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        _, access, _, _ = await issue_oauth_tokens(client)
        oauth = {"Authorization": f"Bearer {access}"}
        shared_session = await init_session(client, oauth)
        await _assert_shared_oauth_senders(client, oauth, shared_session)
        assert len(backend.agents_by_uuid) == 3


async def _assert_shared_oauth_senders(
    client: httpx.AsyncClient, oauth: dict[str, str], shared_session: dict[str, str]
) -> None:
    identities: dict[str, object] = {}
    for name in (
        "Claude Duet",
        "Claude Code A",
        "Claude Code B",
    ):
        claimed = await call_tool(
            client,
            10,
            "register_agent",
            {"label": name},
            shared_session,
        )
        assert claimed["isError"] is False
        identities[name] = OBJ.validate_python(claimed["structuredContent"])["uuid"]

    reconnected = await init_session(client, oauth)
    assert reconnected["Mcp-Session-Id"] != shared_session["Mcp-Session-Id"]
    for name, request_headers in zip(identities, (shared_session, oauth, reconnected), strict=True):
        result = await call_tool(
            client,
            11,
            "send_message",
            {"caller": identities[name], "to": 405, "content": name},
            request_headers,
        )
        assert (
            OBJ.validate_python(result["structuredContent"])["from_agent_uuid"] == identities[name]
        )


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

        missing_sse = await client.get("/mcp?once=1", headers=s1)
        assert missing_sse.status_code == 400
        bridge_headers = {**s1, "X-Meiva-Agent-UUID": "u-1"}
        denied_sse = await client.get(f"/mcp?agent_uuid={gpt_uuid}&once=1", headers=bridge_headers)
        assert denied_sse.status_code == 403
        allowed_sse = await client.get(f"/mcp?agent_uuid={agy_uuid}&once=1", headers=bridge_headers)
        assert allowed_sse.status_code == 200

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


async def test_report_runtime_state_validation_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await init_session(client, hdrs)
        claimed = await call_tool(
            client,
            101,
            "register_agent",
            {"label": "Agy"},
            session_hdrs,
        )
        assert claimed["isError"] is False

        ok = await call_tool(
            client,
            102,
            "report_runtime_state",
            {
                "caller": "u-1",
                "status": "running",
                "subagents": [
                    {
                        "external_id": "sub-1",
                        "label": "Codebase Researcher",
                        "status": "running",
                        "started_at": "2026-12-16T10:00:00Z",
                        "last_active_at": "2026-12-16T10:00:05+00:00",
                        "active_workers_count": 2,
                    }
                ],
            },
            session_hdrs,
        )
        assert ok["isError"] is False
        sc = OBJ.validate_python(ok["structuredContent"])
        assert sc["status"] == "running"
        assert sc["subagents_count"] == 1

        cleared = await call_tool(
            client,
            103,
            "report_runtime_state",
            {"caller": "u-1", "status": "online", "subagents": []},
            session_hdrs,
        )
        assert cleared["isError"] is False
        assert OBJ.validate_python(cleared["structuredContent"])["subagents_count"] == 0

        for bad_args in (
            {},
            {"status": "broken"},
            {"subagents": [{"external_id": "  ", "status": "running"}]},
            {"subagents": [{"external_id": "sub-1", "status": "unknown"}]},
            {
                "subagents": [
                    {
                        "external_id": "sub-1",
                        "status": "running",
                        "started_at": "2026-12-16T10:00:00",
                    }
                ]
            },
            {
                "subagents": [
                    {
                        "external_id": "sub-1",
                        "status": "running",
                        "active_workers_count": -1,
                    }
                ]
            },
        ):
            bad = await call_tool(
                client,
                104,
                "report_runtime_state",
                {**bad_args, "caller": "u-1"},
                session_hdrs,
            )
            assert bad["isError"] is True
