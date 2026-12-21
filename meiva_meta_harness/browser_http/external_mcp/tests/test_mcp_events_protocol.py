from __future__ import annotations

import base64
import json
import logging
from datetime import timedelta

import httpx
import jsonschema
import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.self_capability import InboxMessageEvent, InboxMessageEventTarget
from base.host.boundary.json_values import is_object_dict
from meiva_meta_harness.browser_http.external_mcp import (
    LocalMcpPrincipal,
    McpService,
    Wakeability,
    sign_webhook_payload,
)
from meiva_meta_harness.browser_http.external_mcp._validation import McpEventParams

from ._fakes import (
    OBJ,
    ROWS,
    TEST_TOKEN,
    fixture_agent_uuid,
    init_session,
    make_unit_app,
)

_STRS = TypeAdapter(list[str])


def _whsec(byte_len: int = 32, fill: int = 0x41) -> str:
    return "whsec_" + base64.b64encode(bytes([fill]) * byte_len).decode("ascii")


def _assert_truncated_delivery(
    delivered: list[tuple[dict[str, str], bytes]],
    payload_schema: dict[str, object],
    *,
    new_secret: str,
    old_secret: str,
) -> None:
    assert len(delivered) == 1
    headers, body = delivered.pop()
    assert len(body) <= 256 * 1024
    parsed = OBJ.validate_python(json.loads(body.decode("utf-8")))
    assert parsed["name"] == "inbox.message_received"
    assert parsed["cursor"] is None
    assert str(parsed["eventId"]).startswith("evt_")
    data = OBJ.validate_python(parsed["data"])
    jsonschema.validate(data, payload_schema)
    assert data["inbox_id"] == 7
    assert data["created_at"] == "2026-12-15T12:00:00Z"
    assert str(data["content"]).endswith("... [truncated]")
    assert headers["webhook-signature"] == sign_webhook_payload(
        new_secret,
        headers["webhook-id"],
        headers["webhook-timestamp"],
        body,
        prev_secret=old_secret,
    )


def _assert_event_descriptor(ev: dict[str, object]) -> None:
    assert ev["name"] == "inbox.message_received"
    assert ev["delivery"] == ["webhook"]
    input_schema = OBJ.validate_python(ev["inputSchema"])
    assert input_schema["additionalProperties"] is False
    assert input_schema["required"] == ["agent_uuid"]
    assert input_schema == InboxMessageEventTarget.model_json_schema()
    payload_schema = OBJ.validate_python(ev["payloadSchema"])
    assert payload_schema["additionalProperties"] is False
    assert payload_schema == InboxMessageEvent.model_json_schema(mode="serialization")
    assert set(_STRS.validate_python(payload_schema["required"])) == {
        "inbox_id",
        "agent_uuid",
        "from_principal",
        "content",
        "created_at",
        "delivery",
    }


async def _rpc(
    client: httpx.AsyncClient,
    rpc_id: int,
    method: str,
    params: dict[str, object],
    headers: dict[str, str],
) -> dict[str, object]:
    resp = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return OBJ.validate_python(resp.json())


async def test_mcp_events_discovery_and_list_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        init_resp = await _rpc(client, 1, "initialize", {"protocolVersion": "2026-07-28"}, hdrs)
        init_result = OBJ.validate_python(init_resp["result"])
        assert init_result["protocolVersion"] == "2026-07-28"
        init_nov = await _rpc(client, 11, "initialize", {"protocolVersion": "2025-11-25"}, hdrs)
        assert OBJ.validate_python(init_nov["result"])["protocolVersion"] == "2025-11-25"
        caps = OBJ.validate_python(init_result["capabilities"])
        assert caps["events"] == {}
        assert "experimental" not in caps

        discover_resp = await _rpc(client, 2, "server/discover", {}, hdrs)
        instructions = str(init_result["instructions"])
        assert discover_resp["result"] == {
            "resultType": "complete",
            "instructions": instructions,
            "supportedVersions": ["2026-07-28"],
            "capabilities": {"tools": {}, "events": {}},
        }

        listed_resp = await _rpc(client, 3, "events/list", {}, hdrs)
        events = ROWS.validate_python(OBJ.validate_python(listed_resp["result"])["events"])
        assert len(events) == 1
        _assert_event_descriptor(events[0])


async def test_mcp_events_instructions_require_a_provisioned_caller() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        init_resp = await _rpc(client, 1, "initialize", {"protocolVersion": "2026-07-28"}, hdrs)
        instructions = str(OBJ.validate_python(init_resp["result"])["instructions"])
    assert "caller" in instructions and "user" in instructions
    assert "register_agent is unavailable" in instructions
    assert "external-bridge" in instructions
    assert "memory_search" in instructions and "memory_read" in instructions


async def test_local_bridge_instructions_point_to_guide_and_environment() -> None:
    _app, _now, backend = make_unit_app()
    service = McpService(backend, tools=())
    principal = LocalMcpPrincipal(client_id="client-1", agent_uuid=fixture_agent_uuid(1))
    for method in ("initialize", "server/discover"):
        resp = await service.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}},
            surface_principal=principal,
        )
        assert resp is not None
        instructions = str(OBJ.validate_python(resp["result"])["instructions"])
        assert "claim_identity" in instructions
        assert "external-bridge" in instructions
        assert "dedicated Meiva workspace" in instructions
        assert "to_user.md" in instructions and "uploads/" in instructions
        assert "separate from whatever local project repository" in instructions
        assert "get_inbox and ack_inbox are not exposed" in instructions
        assert "memory_search" in instructions and "memory_read" in instructions


async def test_only_wakeable_oauth_clients_can_request_callback_verification() -> None:
    verified: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        verified.append(str(request.url))
        body = OBJ.validate_json(request.content)
        return httpx.Response(200, json={"challenge": body["challenge"]})

    app, _, backend = make_unit_app(webhook_transport=httpx.MockTransport(handler))
    agent = str((await backend.register_agent("Cloud Personal"))["uuid"])
    params: dict[str, object] = {
        "name": "inbox.message_received",
        "arguments": {"agent_uuid": agent},
        "delivery": {
            "mode": "webhook",
            "url": "https://hooks.example.com/cb",
            "secret": _whsec(),
        },
    }
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        headers = backend.oauth_headers(agent, Wakeability.PULL_ONLY)
        result = await _rpc(client, 1, "events/subscribe", params, headers)
        assert "wakeable OAuth client" in str(OBJ.validate_python(result["error"])["message"])
        assert verified == [] and backend.subs == []
        headers = backend.oauth_headers(agent, Wakeability.WAKEABLE)
        result = await _rpc(client, 2, "events/subscribe", params, headers)
        assert "id" in OBJ.validate_python(result["result"])
    assert verified == ["https://hooks.example.com/cb"]
    assert len(backend.subs) == 1


async def test_mcp_events_rejects_invalid_secret_ttl_and_agent_unit() -> None:
    app, _now_box, backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        agent_uuid = str((await backend.register_agent("Agent 1"))["uuid"])
        session_hdrs = await init_session(client, backend.oauth_headers(agent_uuid))
        for bad_secret in (
            "not-whsec",
            "whsec_***",
            "whsec_" + ("A" * 33),
            _whsec(23),
            _whsec(23).rstrip("="),
            _whsec(65),
        ):
            bad_resp = await _rpc(
                client,
                11,
                "events/subscribe",
                {
                    "name": "inbox.message_received",
                    "arguments": {"agent_uuid": agent_uuid},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://hooks.example.com/cb",
                        "secret": bad_secret,
                    },
                },
                session_hdrs,
            )
            assert OBJ.validate_python(bad_resp["error"])["code"] == -32602
        for bad_ttl in (0, -5, True, "60000"):
            bad_ttl_resp = await _rpc(
                client,
                12,
                "events/subscribe",
                {
                    "name": "inbox.message_received",
                    "arguments": {"agent_uuid": agent_uuid},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://hooks.example.com/cb",
                        "secret": _whsec(24),
                    },
                    "ttlMs": bad_ttl,
                },
                session_hdrs,
            )
            assert OBJ.validate_python(bad_ttl_resp["error"])["code"] == -32602
        wrong_agent = await _rpc(
            client,
            13,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": "other-uuid"},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://hooks.example.com/cb",
                    "secret": _whsec(24),
                },
            },
            {**session_hdrs, "X-Meiva-Agent-UUID": fixture_agent_uuid(1)},
        )
        assert OBJ.validate_python(wrong_agent["error"])["code"] == -32602


async def test_mcp_events_ttl_cache_and_unsubscribe_unit() -> None:
    verify_calls: list[dict[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = OBJ.validate_python(json.loads(req.content.decode("utf-8")))
        verify_calls.append(dict(req.headers))
        return httpx.Response(200, json={"challenge": body["challenge"]})

    app, now_box, backend = make_unit_app(webhook_transport=httpx.MockTransport(handler))
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        u1 = str((await backend.register_agent("Agent 1"))["uuid"])
        session_hdrs = await init_session(client, backend.oauth_headers(u1))

        min_ttl_resp = await _rpc(
            client,
            14,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": u1},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://hooks.example.com/cb",
                    "secret": _whsec(24),
                },
                "ttlMs": 10_000,
            },
            session_hdrs,
        )
        min_res = OBJ.validate_python(min_ttl_resp["result"])
        assert min_res["refreshBefore"] == "2026-12-15T12:01:00Z"
        assert len(verify_calls) == 1
        assert verify_calls[0]["webhook-id"].startswith("msg_verification_")

        null_ttl_resp = await _rpc(
            client,
            15,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": u1},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://hooks.example.com/cb",
                    "secret": _whsec(64),
                },
                "ttlMs": None,
            },
            session_hdrs,
        )
        null_res = OBJ.validate_python(null_ttl_resp["result"])
        assert null_res["id"] == min_res["id"]
        assert null_res["refreshBefore"] is None
        assert len(verify_calls) == 1

        now_box[0] = now_box[0] + timedelta(seconds=301)
        _ = await _rpc(
            client,
            16,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": u1},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://hooks.example.com/cb",
                    "secret": _whsec(64),
                },
                "ttlMs": 300_000,
            },
            session_hdrs,
        )
        assert len(verify_calls) == 2

        unsub = await _rpc(
            client,
            17,
            "events/unsubscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": u1},
                "delivery": {"mode": "webhook", "url": "https://hooks.example.com/cb"},
            },
            session_hdrs,
        )
        assert unsub["result"] == {}
        assert backend.subs == []
        unsub_again = await _rpc(
            client,
            18,
            "events/unsubscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": u1},
                "delivery": {"mode": "webhook", "url": "https://hooks.example.com/cb"},
            },
            session_hdrs,
        )
        assert unsub_again["result"] == {}


async def test_mcp_events_verification_failure_codes_unit() -> None:
    mode = "mismatch"

    def handler(req: httpx.Request) -> httpx.Response:
        del req
        if mode == "mismatch":
            return httpx.Response(200, json={"challenge": "wrong"})
        if mode == "http_error":
            return httpx.Response(503)
        raise httpx.ReadTimeout("timed out")

    app, _now, backend = make_unit_app(webhook_transport=httpx.MockTransport(handler))
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        agent_uuid = str((await backend.register_agent("Fail"))["uuid"])
        session_hdrs = await init_session(client, backend.oauth_headers(agent_uuid))
        for next_mode, expected_reason in (
            ("mismatch", "challenge_failed"),
            ("http_error", "http_error"),
            ("timeout", "timeout"),
        ):
            mode = next_mode
            resp = await _rpc(
                client,
                2,
                "events/subscribe",
                {
                    "name": "inbox.message_received",
                    "arguments": {"agent_uuid": agent_uuid},
                    "delivery": {
                        "mode": "webhook",
                        "url": f"https://hooks.example.com/{next_mode}",
                        "secret": _whsec(32),
                    },
                },
                session_hdrs,
            )
            err = OBJ.validate_python(resp["error"])
            assert err["code"] == -32015
            assert OBJ.validate_python(err["data"]) == {"reason": expected_reason}


async def test_mcp_events_rotation_truncation_expiry_and_retry_unit() -> None:
    delivered: list[tuple[dict[str, str], bytes]] = []
    next_statuses: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = OBJ.validate_python(json.loads(req.content.decode("utf-8")))
        if is_object_dict(body) and body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        delivered.append((dict(req.headers), req.content))
        code = next_statuses.pop(0) if next_statuses else 200
        return httpx.Response(code)

    app, now_box, backend = make_unit_app(webhook_transport=httpx.MockTransport(handler))
    old_secret = _whsec(32, 0x41)
    new_secret = _whsec(32, 0x42)

    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        listed = await _rpc(
            client, 99, "events/list", {}, {"Authorization": f"Bearer {TEST_TOKEN}"}
        )
        event = ROWS.validate_python(OBJ.validate_python(listed["result"])["events"])[0]
        payload_schema = OBJ.validate_python(event["payloadSchema"])
        agent_uuid = str((await backend.register_agent("Rot"))["uuid"])
        session_hdrs = await init_session(client, backend.oauth_headers(agent_uuid))

        _ = await _rpc(
            client,
            2,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": agent_uuid},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://hooks.example.com/rot",
                    "secret": old_secret,
                },
                "ttlMs": 600_000,
            },
            session_hdrs,
        )
        _ = await _rpc(
            client,
            3,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": agent_uuid},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://hooks.example.com/rot",
                    "secret": new_secret,
                },
                "ttlMs": 600_000,
            },
            session_hdrs,
        )

        oversized = "x" * (300 * 1024)
        _ = await backend.deliver_inbox(agent_uuid, oversized, inbox_id=7)
        _assert_truncated_delivery(
            delivered,
            payload_schema,
            new_secret=new_secret,
            old_secret=old_secret,
        )

        now_box[0] = now_box[0] + timedelta(minutes=5, seconds=1)
        next_statuses.extend([503, 200])
        _ = await backend.deliver_inbox(agent_uuid, "retry me", inbox_id=8)
        assert len(delivered) == 2
        assert delivered[0][0]["webhook-id"] == delivered[1][0]["webhook-id"]
        h2, b2 = delivered[1]
        assert h2["webhook-signature"] == sign_webhook_payload(
            new_secret, h2["webhook-id"], h2["webhook-timestamp"], b2
        )
        delivered.clear()

        next_statuses.append(413)
        _ = await backend.deliver_inbox(agent_uuid, "too big", inbox_id=9)
        assert len(delivered) == 1
        delivered.clear()

        next_statuses.append(410)
        _ = await backend.deliver_inbox(agent_uuid, "gone", inbox_id=10)
        assert len(delivered) == 1
        assert backend.subs == []
        delivered.clear()

        _ = await _rpc(
            client,
            4,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": agent_uuid},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://hooks.example.com/exp",
                    "secret": new_secret,
                },
                "ttlMs": 60_000,
            },
            session_hdrs,
        )
        now_box[0] = now_box[0] + timedelta(seconds=61)
        _ = await backend.deliver_inbox(agent_uuid, "after expiry", inbox_id=11)
        assert delivered == []


async def test_webhook_inbox_payload_carries_delivery() -> None:
    delivered: list[bytes] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = OBJ.validate_python(json.loads(req.content.decode("utf-8")))
        if is_object_dict(body) and body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        delivered.append(req.content)
        return httpx.Response(200)

    app, _now_box, backend = make_unit_app(webhook_transport=httpx.MockTransport(handler))
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        agent_uuid = str((await backend.register_agent("Web"))["uuid"])
        session_hdrs = await init_session(client, backend.oauth_headers(agent_uuid))
        _ = await _rpc(
            client,
            2,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": agent_uuid},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://hooks.example.com/delivery",
                    "secret": _whsec(),
                },
            },
            session_hdrs,
        )
        _ = await backend.deliver_inbox(agent_uuid, "queued", inbox_id=3, delivery="queue")
    (body,) = delivered
    parsed = OBJ.validate_python(json.loads(body.decode("utf-8")))
    data = OBJ.validate_python(parsed["data"])
    assert data["delivery"] == "queue"


def test_webhook_encoder_rejects_incomplete_event_payloads_without_coercion() -> None:
    valid = {
        "inbox_id": 7,
        "agent_uuid": fixture_agent_uuid(1),
        "agent_alias": 1,
        "from_principal": "user",
        "from_alias": None,
        "content": "hello",
        "created_at": "2026-12-15T12:00:00Z",
        "delivery": "steer",
    }
    for bad in (
        {key: value for key, value in valid.items() if key != "inbox_id"},
        {**valid, "inbox_id": 0},
        {key: value for key, value in valid.items() if key != "created_at"},
        {**valid, "from_principal": ""},
        {**valid, "delivery": "later"},
        {**valid, "extra": True},
    ):
        with pytest.raises(ValueError):
            _ = McpEventParams.build_webhook_body(
                "evt_1", "2026-12-15T12:00:00Z", fixture_agent_uuid(1), bad
            )


async def test_mcp_events_fake_ip_ergonomics_and_sanitized_logs_unit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        body = OBJ.validate_python(json.loads(req.content.decode("utf-8")))
        if is_object_dict(body) and body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(202)

    caplog.set_level(logging.WARNING)

    app_default, _now, backend = make_unit_app(
        webhook_transport=httpx.MockTransport(handler),
        resolve_host=lambda _h: ("198.18.0.48",),
    )
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app_default)
    ) as client:
        agent_uuid = str((await backend.register_agent("Dot"))["uuid"])
        session_hdrs = await init_session(client, backend.oauth_headers(agent_uuid))
        rejected = await _rpc(
            client,
            2,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": agent_uuid},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://chatgpt.com/secret-path?tok=secret-q",
                    "secret": _whsec(32),
                },
            },
            session_hdrs,
        )
        assert OBJ.validate_python(rejected["error"])["code"] == -32602

    caplog.clear()
    unpadded_secret = _whsec(25).rstrip("=")
    app_optin, _now2, backend2 = make_unit_app(
        webhook_transport=httpx.MockTransport(handler),
        allow_fake_ip_webhooks=True,
        resolve_host=lambda _h: ("198.18.0.48",),
    )
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app_optin)
    ) as client:
        agent_uuid = str((await backend2.register_agent("Dot2"))["uuid"])
        session_hdrs = await init_session(client, backend2.oauth_headers(agent_uuid))
        sub = await _rpc(
            client,
            3,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": agent_uuid},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://chatgpt.com/secret-path?tok=secret-q",
                    "secret": unpadded_secret,
                },
            },
            session_hdrs,
        )
        assert str(OBJ.validate_python(sub["result"])["id"]).startswith("sub_")
        _ = await backend2.deliver_inbox(agent_uuid, "hello", inbox_id=1)

        literal_rejected = await _rpc(
            client,
            4,
            "events/subscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": agent_uuid},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://198.18.0.48/cb",
                    "secret": unpadded_secret,
                },
            },
            session_hdrs,
        )
        assert OBJ.validate_python(literal_rejected["error"])["code"] == -32602

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "host=chatgpt.com" in joined_logs
    assert "Webhook delivery ok" in joined_logs
    for sensitive in ("secret-path", "secret-q", "whsec_", unpadded_secret):
        assert sensitive not in joined_logs
