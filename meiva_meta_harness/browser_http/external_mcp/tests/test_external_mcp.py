from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import jsonschema
import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.agent_roster import AgentDirectoryQuery
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.external_mcp import sign_webhook_payload, validate_webhook_url

from ._fakes import (
    OBJ,
    ROWS,
    TEST_TOKEN,
    call_tool,
    fixture_agent_uuid,
    init_session,
    make_unit_app,
    resolve_public,
)

_TEST_WHSEC = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
_REQUIRED_NAMES = TypeAdapter(list[str])


async def _init_session(client: httpx.AsyncClient, hdrs: dict[str, str]) -> dict[str, str]:
    return await init_session(client, hdrs)


async def test_mcp_rpc_options_unauth_and_session_lifecycle_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        preflight = await client.options("/mcp")
        assert preflight.status_code == 204
        assert preflight.headers["allow"] == "POST, GET, DELETE, OPTIONS"
        assert "Mcp-Session-Id" in preflight.headers["access-control-expose-headers"]
        assert "X-Meiva-Agent-UUID" in preflight.headers["access-control-allow-headers"]

        unauth = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert unauth.status_code == 401
        assert "resource_metadata" in unauth.headers["www-authenticate"]

        session_hdrs = await _init_session(client, hdrs)
        session_id = session_hdrs["Mcp-Session-Id"]
        notif = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=session_hdrs,
        )
        assert notif.status_code == 202
        assert notif.headers["mcp-session-id"] == session_id

        closed = await client.delete("/mcp", headers=session_hdrs)
        assert closed.status_code == 204
        assert closed.headers["mcp-session-id"] == session_id


async def test_register_agent_label_validation_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await _init_session(client, hdrs)
        missing_label = await call_tool(
            client,
            100,
            "register_agent",
            {},
            session_hdrs,
        )
        assert missing_label["isError"] is True
        blank_label = await call_tool(
            client,
            101,
            "register_agent",
            {"label": "   "},
            session_hdrs,
        )
        assert blank_label["isError"] is True
        claimed = await call_tool(
            client,
            102,
            "register_agent",
            {"label": "PR Reviewer"},
            session_hdrs,
        )
        assert claimed["isError"] is False
        assert OBJ.validate_python(claimed["structuredContent"])["label"] == "PR Reviewer"
        assert OBJ.validate_python(claimed["structuredContent"])["alias"] == 1


async def _assert_tools_catalog_and_removed_tools(
    client: httpx.AsyncClient,
    session_hdrs: dict[str, str],
    by_name: dict[str, dict[str, object]],
) -> None:
    expected_tools = {
        "register_agent",
        "set_label",
        "get_inbox",
        "ack_inbox",
        "display_to_user",
        "ask",
        "close_question",
        "list_open_questions",
        "list_agents",
        "get_status",
        "get_last_message",
        "send_message",
        "spawn_agent",
        "interrupt_agent",
        "list_machines",
        "list_schedules",
        "get_schedule",
        "create_schedule",
        "manage_schedule",
        "memory_search",
        "memory_read",
        "set_steps",
    }
    assert expected_tools == set(by_name)
    assert len(by_name) == 22
    assert "human user" in str(by_name["display_to_user"]["description"]).lower()
    assert "agent-to-agent" in str(by_name["send_message"]["description"]).lower()
    for removed_tool in (
        "subscribe_events",
        "unsubscribe_events",
        "list_subscriptions",
        "report_runtime_state",
    ):
        assert removed_tool not in by_name
        unknown = await call_tool(client, 30, removed_tool, {}, session_hdrs)
        assert unknown["isError"] is True


def _assert_caller_name_schema(tools: dict[str, dict[str, object]]) -> None:
    identity_tools = {
        "set_label",
        "get_inbox",
        "ack_inbox",
        "display_to_user",
        "ask",
        "close_question",
        "list_open_questions",
        "set_steps",
        "send_message",
        "spawn_agent",
    }
    for name, tool in tools.items():
        schema = OBJ.validate_python(tool["inputSchema"])
        assert ("caller" in _REQUIRED_NAMES.validate_python(schema.get("required", []))) == (
            name in identity_tools
        )
    schema = OBJ.validate_python(tools["send_message"]["inputSchema"])
    assert "ask the user" in str(schema)


def _assert_set_steps_schema(tools: dict[str, dict[str, object]]) -> None:
    schema = OBJ.validate_python(tools["set_steps"]["inputSchema"])
    caller = "0190a000-0000-7000-8000-000000000305"
    step = {"title": "Inspect", "status": "in_progress"}
    jsonschema.validate({"caller": caller, "goal": "Ship it", "steps": [step]}, schema)
    jsonschema.validate({"caller": caller, "steps": []}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"caller": caller, "steps": [step]}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"caller": caller, "goal": "Ship it", "steps": []}, schema)


async def test_mcp_tools_list_and_spawn_unit() -> None:
    app, _now, backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await _init_session(client, hdrs)
        session_id = session_hdrs["Mcp-Session-Id"]
        tools_resp = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=session_hdrs,
        )
        assert tools_resp.headers["mcp-session-id"] == session_id
        by_name = {
            str(t["name"]): t for t in ROWS.validate_python(tools_resp.json()["result"]["tools"])
        }
        assert "post_reply" not in by_name
        assert "report_runtime_state" not in by_name
        await _assert_tools_catalog_and_removed_tools(client, session_hdrs, by_name)
        _assert_caller_name_schema(by_name)
        _assert_set_steps_schema(by_name)

        removed = await call_tool(client, 3, "post_reply", {"content": "nope"}, session_hdrs)
        assert removed["isError"] is True
        spawn_args = {"model": "gemini-4-hydrogen"}
        unbound = await call_tool(client, 4, "spawn_agent", spawn_args, session_hdrs)
        assert unbound["isError"] is True
        assert "caller" in str(unbound)
        assert backend.peer_calls == []
        claimed = await call_tool(
            client,
            5,
            "register_agent",
            {"label": "Spawning Agent"},
            session_hdrs,
        )
        assert claimed["isError"] is False
        spawned = await call_tool(
            client,
            6,
            "spawn_agent",
            {**spawn_args, "caller": fixture_agent_uuid(1)},
            session_hdrs,
        )
        assert spawned["isError"] is False
        assert OBJ.validate_python(spawned["structuredContent"])["alias"] == 406
        assert backend.peer_calls == [
            ("spawn_agent", {"caller": fixture_agent_uuid(1), "model": "gemini-4-hydrogen"})
        ]


async def test_mcp_webhook_subscription_delivery_and_sse_unit() -> None:
    captured: list[tuple[dict[str, str], bytes]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        parsed = object_of(json.loads, req.content.decode("utf-8"))
        if is_object_dict(parsed) and parsed.get("type") == "verification":
            return httpx.Response(200, json={"challenge": parsed["challenge"]})
        captured.append((dict(req.headers), req.content))
        return httpx.Response(202)

    app, _now, backend = make_unit_app(webhook_transport=httpx.MockTransport(handler))
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await _init_session(client, hdrs)
        session_id = session_hdrs["Mcp-Session-Id"]
        claimed = await call_tool(
            client,
            4,
            "register_agent",
            {"label": "Webhook Agent"},
            session_hdrs,
        )
        assert claimed["isError"] is False
        agent_uuid = str(OBJ.validate_python(claimed["structuredContent"])["uuid"])

        sub_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "events/subscribe",
                "params": {
                    "name": "inbox.message_received",
                    "arguments": {"agent_uuid": agent_uuid},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://hooks.example.com/cb",
                        "secret": _TEST_WHSEC,
                    },
                },
            },
            headers=session_hdrs,
        )
        sub_res = OBJ.validate_python(sub_resp.json()["result"])
        assert str(sub_res["id"]).startswith("sub_")
        assert sub_res["truncated"] is False

        _ = await backend.deliver_inbox(agent_uuid, "Deployment ready", inbox_id=1)
        assert len(captured) == 1
        req_hdrs, body = captured[0]
        assert req_hdrs["x-mcp-subscription-id"] == sub_res["id"]
        assert req_hdrs["webhook-signature"] == sign_webhook_payload(
            _TEST_WHSEC,
            req_hdrs["webhook-id"],
            req_hdrs["webhook-timestamp"],
            body,
        )

        sse = await client.get(f"/mcp?once=1&agent_uuid={agent_uuid}", headers=session_hdrs)
        assert sse.status_code == 200
        assert sse.headers["mcp-session-id"] == session_id
        assert "event: message" in sse.text
        assert "inbox_message" in sse.text


async def test_mcp_identity_and_inbox_tools_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await _init_session(client, hdrs)
        claimed = await call_tool(
            client,
            1,
            "register_agent",
            {"label": "Architect"},
            session_hdrs,
        )
        claimed_data = OBJ.validate_python(claimed["structuredContent"])
        assert claimed_data["alias"] == 1
        claimed_uuid = str(claimed_data["uuid"])
        relabeled = await call_tool(
            client,
            2,
            "set_label",
            {"caller": fixture_agent_uuid(1), "label": "MCP Steward"},
            session_hdrs,
        )
        assert OBJ.validate_python(relabeled["structuredContent"])["label"] == "MCP Steward"
        cleared = await call_tool(
            client, 3, "set_label", {"caller": fixture_agent_uuid(1), "label": ""}, session_hdrs
        )
        assert OBJ.validate_python(cleared["structuredContent"])["label"] == ""

        inbox = await call_tool(
            client, 4, "get_inbox", {"caller": fixture_agent_uuid(1)}, session_hdrs
        )
        assert (
            len(ROWS.validate_python(OBJ.validate_python(inbox["structuredContent"])["messages"]))
            == 1
        )
        acked = await call_tool(
            client,
            5,
            "ack_inbox",
            {"caller": fixture_agent_uuid(1), "inbox_ids": [1]},
            session_hdrs,
        )
        assert OBJ.validate_python(acked["structuredContent"])["acked"] == 1

        by_header = await call_tool(
            client,
            66,
            "set_label",
            {"caller": fixture_agent_uuid(1), "label": "Header Rebound"},
            {**hdrs, "X-Meiva-Agent-UUID": fixture_agent_uuid(1)},
        )
        assert by_header["isError"] is False
        assert OBJ.validate_python(by_header["structuredContent"])["agent_uuid"] == claimed_uuid


async def test_mcp_ask_and_question_lifecycle_tools_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await _init_session(client, hdrs)
        _ = await call_tool(
            client,
            1,
            "register_agent",
            {"label": "Questioner"},
            session_hdrs,
        )
        asked = await call_tool(
            client,
            6,
            "ask",
            {
                "caller": fixture_agent_uuid(1),
                "questions": [
                    {
                        "title": "Select rollout mode",
                        "content": "Choose one option",
                        "type": "single_select",
                        "options": [
                            {"id": "canary", "label": "Canary", "description": "10% traffic"},
                            {"id": "full", "label": "Full"},
                        ],
                        "note_suggestion": "Start with canary",
                    },
                    {"title": "Extra notes"},
                ],
                "operation_key": "ask-op-1",
            },
            session_hdrs,
        )
        assert OBJ.validate_python(asked["structuredContent"])["question_ids"] == [1, 2]
        bad_ask = await call_tool(
            client,
            7,
            "ask",
            {
                "caller": fixture_agent_uuid(1),
                "questions": [{"title": "Bad", "options": [{"id": "a", "label": "A"}]}],
            },
            session_hdrs,
        )
        assert bad_ask["isError"] is True

        open_q = await call_tool(
            client, 8, "list_open_questions", {"caller": fixture_agent_uuid(1)}, session_hdrs
        )
        assert (
            len(ROWS.validate_python(OBJ.validate_python(open_q["structuredContent"])["questions"]))
            == 2
        )
        closed_q = await call_tool(
            client,
            9,
            "close_question",
            {"caller": fixture_agent_uuid(1), "question_id": 1},
            session_hdrs,
        )
        assert OBJ.validate_python(closed_q["structuredContent"])["closed"] is True
        open_q2 = await call_tool(
            client, 10, "list_open_questions", {"caller": fixture_agent_uuid(1)}, session_hdrs
        )
        assert (
            len(
                ROWS.validate_python(OBJ.validate_python(open_q2["structuredContent"])["questions"])
            )
            == 1
        )


async def test_mcp_agent_listing_messaging_and_interrupt_tools_unit() -> None:
    app, _now, backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await _init_session(client, hdrs)
        claimed = await call_tool(
            client,
            10,
            "register_agent",
            {"label": "Sender"},
            session_hdrs,
        )
        claimed_uuid = str(OBJ.validate_python(claimed["structuredContent"])["uuid"])
        agents_page = await call_tool(
            client,
            11,
            "list_agents",
            {
                "display_to_user": True,
                "query": "Lead",
                "before_alias": 500,
                "limit": 10,
            },
            session_hdrs,
        )
        page_data = OBJ.validate_python(agents_page["structuredContent"])
        assert page_data == {
            "agents": [{"uuid": "u-405", "alias": 405, "label": "Lead"}],
            "total": 1,
            "next_cursor": None,
        }
        assert backend.directory_reads == [
            (
                AgentDirectoryQuery(display_to_user=True, query="Lead", before_alias=500, limit=10),
                "gateway_token",
            )
        ]

        status_res = await call_tool(client, 12, "get_status", {"agent": 405}, session_hdrs)
        assert OBJ.validate_python(status_res["structuredContent"])["status"] == "idling"
        last_res = await call_tool(client, 13, "get_last_message", {"agent": 405}, session_hdrs)
        assert OBJ.validate_python(last_res["structuredContent"])["text"] == "ok"
        sent_res = await call_tool(
            client,
            14,
            "send_message",
            {
                "caller": fixture_agent_uuid(1),
                "to": 405,
                "content": "ping",
                "operation_key": "msg-1",
            },
            session_hdrs,
        )
        sent_data = OBJ.validate_python(sent_res["structuredContent"])
        assert (
            sent_data["uuid"],
            sent_data["alias"],
            sent_data["label"],
            sent_data["delivered"],
            sent_data["inbox_id"],
        ) == ("u-405", 405, "Lead", True, 1)
        assert backend.peer_calls[-1] == (
            "send_message",
            {"caller": claimed_uuid, "to": 405, "content": "ping", "operation_key": "msg-1"},
        )

        interrupted = await call_tool(
            client,
            15,
            "interrupt_agent",
            {"agent": 405, "message": "Stop and re-read spec", "operation_key": "int-1"},
            hdrs,
        )
        assert OBJ.validate_python(interrupted["structuredContent"]) == {
            "uuid": "u-405",
            "alias": 405,
            "label": "Lead",
            "interrupted": True,
            "inbox_id": 1,
        }
        assert backend.peer_calls[-1] == (
            "interrupt_agent",
            {"agent": 405, "message": "Stop and re-read spec", "operation_key": "int-1"},
        )


async def test_mcp_machines_schedules_memory_and_events_tools_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await _init_session(client, hdrs)
        _ = await call_tool(
            client,
            15,
            "register_agent",
            {"label": "Scheduler"},
            session_hdrs,
        )
        machines = await call_tool(client, 16, "list_machines", {}, session_hdrs)
        assert (
            len(
                ROWS.validate_python(OBJ.validate_python(machines["structuredContent"])["machines"])
            )
            == 1
        )
        for name, arguments in (
            ("get_status", {}),
            ("get_status", {"agent": True}),
            ("get_status", {"agent": 405, "extra": True}),
            ("get_last_message", {}),
            ("get_last_message", {"agent": "   "}),
            ("list_machines", {"extra": True}),
        ):
            rejected = await call_tool(client, 16, name, arguments, session_hdrs)
            assert rejected["isError"] is True, (name, arguments)
        scheds = await call_tool(client, 17, "list_schedules", {}, hdrs)
        assert (
            len(ROWS.validate_python(OBJ.validate_python(scheds["structuredContent"])["schedules"]))
            == 1
        )
        sched = await call_tool(client, 18, "get_schedule", {"schedule_id": 1}, hdrs)
        assert OBJ.validate_python(sched["structuredContent"])["name"] == "nightly-audit"

        created_sched = await call_tool(
            client,
            19,
            "create_schedule",
            {
                "name": "ping-worker",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "message": "Check health",
                "target_agent": 405,
            },
            hdrs,
        )
        assert OBJ.validate_python(created_sched["structuredContent"])["id"] == 2
        bad_sched = await call_tool(
            client,
            20,
            "create_schedule",
            {"name": "bad", "trigger_kind": "every", "interval_seconds": 10, "message": "x"},
            hdrs,
        )
        assert bad_sched["isError"] is True
        managed = await call_tool(
            client, 21, "manage_schedule", {"schedule_id": 2, "action": "disable"}, hdrs
        )
        assert OBJ.validate_python(managed["structuredContent"])["action"] == "disable"

        mem_hits = await call_tool(
            client, 22, "memory_search", {"query": "deployment rules", "k": 3}, hdrs
        )
        assert (
            len(ROWS.validate_python(OBJ.validate_python(mem_hits["structuredContent"])["results"]))
            == 1
        )
        mem_note = await call_tool(client, 23, "memory_read", {"path": "rulings/test.md"}, hdrs)
        assert "Note rulings/test.md" in str(
            OBJ.validate_python(mem_note["structuredContent"])["content"]
        )
        bad_mem = await call_tool(client, 24, "memory_read", {"path": "../secret.md"}, hdrs)
        assert bad_mem["isError"] is True

        poll_resp = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 25, "method": "events/poll", "params": {}},
            headers=session_hdrs,
        )
        assert OBJ.validate_python(poll_resp.json()["error"])["code"] == -32601


async def test_oauth_protected_resource_metadata_unit() -> None:
    app, _now_box, _backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        root_meta = await client.get("/.well-known/oauth-protected-resource")
        scoped_meta = await client.get("/.well-known/oauth-protected-resource/mcp")
        assert root_meta.status_code == 200
        assert scoped_meta.status_code == 200
        assert root_meta.json() == scoped_meta.json()
        assert root_meta.json()["resource"] == "https://net.ts.net/mcp"


async def test_oauth_pkce_dcr_claude_duet_resource_and_rotation_unit() -> None:
    app, now_box, _backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        reg = await client.post(
            "/oauth/register",
            json={
                "client_name": "Claude Duet",
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            },
        )
        reg_json = OBJ.validate_python(reg.json())
        assert reg_json["grant_types"] == ["authorization_code", "refresh_token"]
        assert reg_json["response_types"] == ["code"]
        assert reg.headers["access-control-allow-origin"] == "*"
        client_id = str(reg_json["client_id"])
        verifier = "fixture-verifier-0123456789abcdef0123456789abcdef"
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .decode("ascii")
            .rstrip("=")
        )
        resource_uri = "https://net.ts.net/mcp"

        consent = await client.get(
            "/oauth/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": resource_uri,
            },
        )
        assert consent.status_code == 200 and "Claude Duet" in consent.text
        assert consent.text.index('value="approve"') < consent.text.index('value="deny"')
        assert f'name="resource" value="{resource_uri}"' in consent.text
        assert (
            consent.headers["content-security-policy"]
            == "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://claude.ai"
        )

        bad = await client.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "scope": "mcp:cluster",
                "state": "s1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": resource_uri,
                "gateway_token": "fixture-wrong",
                "decision": "approve",
            },
            follow_redirects=False,
        )
        assert bad.status_code == 401 and f'name="resource" value="{resource_uri}"' in bad.text
        assert bad.headers["cache-control"] == "no-store"
        assert (
            bad.headers["content-security-policy"]
            == "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://claude.ai"
        )

        ok = await client.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "scope": "mcp:cluster",
                "state": "s1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": resource_uri,
                "gateway_token": TEST_TOKEN,
                "decision": "approve",
            },
            follow_redirects=False,
        )
        code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
        tok = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "code_verifier": verifier,
                "resource": resource_uri,
            },
        )
        assert tok.status_code == 200
        access = str(OBJ.validate_python(tok.json())["access_token"])
        refresh = str(OBJ.validate_python(tok.json())["refresh_token"])

        ping = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 9, "method": "ping"},
            headers={"Authorization": f"Bearer {access}"},
        )
        assert ping.status_code == 200 and ping.json()["result"] == {}

        now_box[0] = now_box[0] + timedelta(minutes=5)
        await _assert_refresh_token_rotation(client, client_id, refresh, access, resource_uri)


async def _assert_refresh_token_rotation(
    client: httpx.AsyncClient,
    client_id: str,
    refresh: str,
    access: str,
    resource_uri: str,
) -> None:
    basic = base64.b64encode(f"{client_id}:".encode("ascii")).decode("ascii")
    refreshed = await client.post(
        "/oauth/token",
        json={
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "resource": resource_uri,
        },
        headers={"Authorization": f"Basic {basic}"},
    )
    ref_json = OBJ.validate_python(refreshed.json())
    assert refreshed.status_code == 200
    assert ref_json["access_token"] != access
    assert refreshed.headers["cache-control"] == "no-store"
    assert refreshed.headers["pragma"] == "no-cache"
    assert refreshed.headers["access-control-allow-origin"] == "*"


def test_webhook_ssrf_validation() -> None:
    cgnat_ip = str(ipaddress.ip_network("100.64.0.0/10")[1])
    for url in (
        "http://example.com/h",
        "https://127.0.0.1/h",
        "https://10.0.0.1/h",
        f"https://{cgnat_ip}/h",
        "https://169.254.169.254/h",
        "https://198.18.0.48/h",
        "https://[::1]/h",
        "https://[fc00::1]/h",
        "https://hooks.example.com/h#frag",
        "https://user:pass@hooks.example.com/h",
    ):
        with pytest.raises(ValueError, match=r"forbidden|https|fragment|credentials"):
            _ = validate_webhook_url(url)
    with pytest.raises(ValueError, match="forbidden"):
        _ = validate_webhook_url(
            "https://internal.local/h", resolve_host=lambda _h: ("192.168.1.5",)
        )
    with pytest.raises(ValueError, match="forbidden"):
        _ = validate_webhook_url("https://chatgpt.com/cb", resolve_host=lambda _h: ("198.18.0.48",))
    assert (
        validate_webhook_url("https://hooks.example.com/h", resolve_host=resolve_public)
        == "https://hooks.example.com/h"
    )
    assert (
        validate_webhook_url(
            "https://chatgpt.com/cb",
            allow_fake_ip=True,
            resolve_host=lambda _h: ("198.18.0.48",),
        )
        == "https://chatgpt.com/cb"
    )
    for blocked_literal in ("https://198.18.0.48/cb", "https://[::ffff:198.18.0.48]/cb"):
        with pytest.raises(ValueError, match="forbidden"):
            _ = validate_webhook_url(blocked_literal, allow_fake_ip=True)
    for blocked_resolved in (
        "10.0.0.1",
        "127.0.0.1",
        "169.254.169.254",
        cgnat_ip,
        "fc00::1",
    ):
        with pytest.raises(ValueError, match="forbidden"):
            _ = validate_webhook_url(
                "https://bad.example.com/cb",
                allow_fake_ip=True,
                resolve_host=lambda _h, ip=blocked_resolved: (ip,),
            )
