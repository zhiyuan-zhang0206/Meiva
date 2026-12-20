from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from contextlib import aclosing
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.self_capability import ClientInboxMessage
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.test_cross_host_inbox_wake import (
    inbound,
    make_bridge,
)
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import AGENT
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.mcp_client import (
    McpRpcError,
    McpStreamableClient,
)
from meiva_meta_harness.harness.antigravity.rpc import AgyPreSubmitError
from meiva_meta_harness.host.net.tests.local_http import serve_asgi

_TEST_BEARER = "bridge-" + hashlib.sha256(b"bridge-client-test").hexdigest()
_OBJ = TypeAdapter(dict[str, object])


def _opt_hdr(request: httpx.Request, name: str) -> str | None:
    val = object_of(request.headers.get, name)
    return val if isinstance(val, str) else None


async def test_mcp_client_rpc_roundtrip_and_tool_error() -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    session_hdr_seen: list[str | None] = []
    client_hdr_seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {_TEST_BEARER}"
        body = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        method = str(body.get("method"))
        rpc_id = body["id"]
        session_hdr_seen.append(_opt_hdr(request, "mcp-session-id"))
        client_hdr_seen.append(_opt_hdr(request, "x-meiva-agent-uuid"))
        if method == "initialize":
            calls.append((method, {}))
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rpc_id, "result": {"protocolVersion": "2025-03-26"}},
                headers={"Mcp-Session-Id": "mcp-sess-1"},
            )
        assert method == "tools/call"
        params = body.get("params")
        assert is_object_dict(params)
        tool_name = str(params["name"])
        args = params.get("arguments")
        arg_dict = dict(args) if is_object_dict(args) else {}
        assert "agent_alias" not in arg_dict
        calls.append((tool_name, arg_dict))
        if tool_name == "get_inbox":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps({"messages": [{"id": 7}]})}
                        ],
                        "structuredContent": {
                            "agent_uuid": "ext-uuid-1",
                            "messages": [
                                {
                                    "id": 7,
                                    "from_principal": "user",
                                    "from_alias": None,
                                    "content": "ping",
                                    "created_at": None,
                                    "operation_key": "message-7",
                                    "delivery": "queue",
                                    "quote": None,
                                }
                            ],
                        },
                        "isError": False,
                    },
                },
            )
        if tool_name == "set_steps":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [{"type": "text", "text": "{}"}],
                        "structuredContent": {
                            "agent_alias": 1,
                            "agent_uuid": "ext-uuid-1",
                            "updated_at": None,
                            "goal": arg_dict["goal"],
                            "steps": [
                                {
                                    "title": "Phase 1",
                                    "status": "in_progress",
                                    "status_changed_at": "2026-12-15T12:00:00Z",
                                }
                            ],
                            "max_visible_items": 6,
                        },
                        "isError": False,
                    },
                },
            )
        if tool_name == "ack_inbox":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [{"type": "text", "text": "unknown agent"}],
                        "isError": True,
                    },
                },
            )
        raise AssertionError(f"unexpected tool {tool_name}")

    counter = 0

    def next_rpc_id() -> int:
        nonlocal counter
        counter += 1
        return counter

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            next_rpc_id=next_rpc_id,
            agent_uuid="ext-uuid-1",
        )
        init_res = await client.initialize()
        assert init_res["protocolVersion"] == "2025-03-26"
        inbox = await client.get_inbox(limit=5)
        assert [(item.id, item.content) for item in inbox] == [(7, "ping")]
        steps_res = await client.set_steps(
            [{"title": "Phase 1", "status": "in_progress"}], goal="Ship phase 1"
        )
        assert steps_res.goal == "Ship phase 1"
        assert [(item.title, item.status) for item in steps_res.steps] == [
            ("Phase 1", "in_progress")
        ]
        assert steps_res.max_visible_items == 6
        with pytest.raises(McpRpcError, match="unknown agent"):
            _ = await client.ack_inbox([7])

    assert session_hdr_seen[0] is None
    assert session_hdr_seen[1:] == ["mcp-sess-1"] * 3
    assert client_hdr_seen == ["ext-uuid-1"] * 4
    assert [name for name, _args in calls] == [
        "initialize",
        "get_inbox",
        "set_steps",
        "ack_inbox",
    ]
    assert calls[2][1] == {
        "caller": "ext-uuid-1",
        "goal": "Ship phase 1",
        "steps": [{"title": "Phase 1", "status": "in_progress"}],
    }


@pytest.mark.parametrize(
    ("tool", "body"),
    [
        ("get_inbox", {"agent_uuid": "fixture"}),
        ("get_inbox", {"agent_uuid": "fixture", "messages": [{"id": 1}]}),
        ("get_inbox", {"agent_uuid": "fixture", "messages": {}}),
        ("ack_inbox", {"agent_uuid": "fixture"}),
        ("ack_inbox", {"agent_uuid": "fixture", "acked": True}),
        ("ack_inbox", {"agent_uuid": "fixture", "acked": 1, "unknown": True}),
    ],
)
async def test_malformed_tool_result_fails_closed(tool: str, body: dict[str, object]) -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"structuredContent": body}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = McpStreamableClient(
            "https://example.test/mcp", lambda: _TEST_BEARER, http, agent_uuid="fixture"
        )
        with pytest.raises(McpRpcError, match=f"Tool {tool} result"):
            if tool == "get_inbox":
                _ = await client.get_inbox()
            else:
                _ = await client.ack_inbox([1])


class _ClientHome:
    def __init__(self) -> None:
        self.pending = True
        self.items = [{"id": 1, "operation_id": "c" * 64, "content": "input", "delivery": "steer"}]
        self.lose_ack = False
        self.ack_keys: list[object] = []
        self.sent: list[str] = []
        self.acked = asyncio.Event()

    def wire(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["x-meiva-client-pairing"] == "test-pairing"
        if req.method == "GET":
            assert req.url.params["binding_id"] == "a" * 32
            return httpx.Response(
                200,
                content=b': subscribed\n\ndata: {"event_type":"inbox_hint"}\n\n',
            )
        call = _OBJ.validate_json(req.content)
        params = _OBJ.validate_python(call["params"])
        args = _OBJ.validate_python(params["arguments"])
        assert args["binding_id"] == "a" * 32 and args["cascade_id"] == "cascade"
        result: dict[str, object]
        if params["name"] == "get_inbox":
            assert args["after_id"] == 0
            result = {"agent_uuid": "fixture-agent", "messages": self.items if self.pending else []}
        else:
            assert params["name"] == "ack_inbox"
            assert args["inbox_ids"] == [1]
            self.ack_keys.append(args["native_key"])
            already = not self.pending
            self.pending = False
            if self.lose_ack:
                self.lose_ack = False
                raise httpx.ReadError("ACK committed before the response was lost")
            self.acked.set()
            result = {
                "agent_uuid": "fixture-agent",
                "acked": int(not already),
                "already_acked": already,
            }
        return httpx.Response(200, json={"result": {"structuredContent": result}})

    async def send(self, text: str, key: str) -> None:
        assert text == "input"
        self.sent.append(key)


def _expected_key() -> str:
    return hashlib.sha256(
        "\0".join(("antigravity", "cascade", "a" * 32, "c" * 64)).encode()
    ).hexdigest()[:32]


async def test_attached_sender_sends_directly_with_a_deterministic_key_and_acks(
    tmp_path: Path,
) -> None:
    home = _ClientHome()
    async with httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http:
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        sender = AttachedSender(mcp, tmp_path / "app.lock", home.send)
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(sender.run())
            _ = await asyncio.wait_for(home.acked.wait(), 2)
            _ = task.cancel()
    assert home.sent == [_expected_key()]
    assert home.ack_keys == [_expected_key()]
    assert not home.pending


async def test_attached_sender_resends_pending_item_with_the_same_key_after_failure(
    tmp_path: Path,
) -> None:
    home = _ClientHome()
    attempts: list[str] = []

    async def send(text: str, key: str) -> None:
        assert text == "input"
        attempts.append(key)
        if len(attempts) == 1:
            raise AgyPreSubmitError("App response lost after submission")

    async with httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http:
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        sender = AttachedSender(mcp, tmp_path / "app.lock", send)
        with pytest.raises(AgyPreSubmitError):
            await sender.sweep()
        assert home.pending and home.ack_keys == []
        await sender.sweep()
    assert attempts == [_expected_key(), _expected_key()]
    assert home.ack_keys == [_expected_key()]


async def test_attached_sender_does_not_resend_after_a_lost_ack_response(
    tmp_path: Path,
) -> None:
    home = _ClientHome()
    home.lose_ack = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(home.wire)) as http:
        mcp = McpStreamableClient(
            mcp_url="https://meiva.example/mcp",
            token_provider=lambda: _TEST_BEARER,
            http_client=http,
            agent_uuid="fixture-agent",
            binding_id="a" * 32,
            cascade_id="cascade",
            client_pairing="test-pairing",
        )
        sender = AttachedSender(mcp, tmp_path / "app.lock", home.send)
        with pytest.raises(httpx.ReadError):
            await sender.sweep()
        assert not home.pending
        await sender.sweep()
    assert home.sent == [_expected_key()]
    assert home.ack_keys == [_expected_key()]


def _event_params(agent: str) -> dict[str, object]:
    return {
        "name": "inbox.message_received",
        "arguments": {"agent_uuid": agent},
        "delivery": {
            "mode": "webhook",
            "url": "https://hooks.example.test/mock",
            "secret": "whsec_" + base64.b64encode(b"x" * 32).decode(),
        },
    }


async def _exercise_self_tools(client: McpStreamableClient) -> None:
    assert "protocolVersion" in await client.initialize()
    assert client.session_id
    with pytest.raises(McpRpcError, match="Register this MCP identity"):
        _ = await client.register_agent("New identity")
    assert (await client.set_label("Worker")).label == "Worker"
    assert (await client.get_status(str(AGENT))).uuid == str(AGENT)
    assert (await client.display_to_user("Ready", operation_key="bridge-ready")).content == "Ready"
    steps = await client.set_steps([{"title": "Start", "status": "pending"}], goal="Ship")
    assert steps.goal == "Ship"
    assert (await client.set_steps([])).steps == []
    assert (await client.ask([{"title": "Proceed?"}], operation_key="bridge-ask")).question_ids


async def test_client_contracts_use_real_capabilities_and_router(tmp_path: Path) -> None:
    webhooks: asyncio.Queue[dict[str, object]] = asyncio.Queue()

    def webhook(req: httpx.Request) -> httpx.Response:
        body = _OBJ.validate_json(req.content)
        if "challenge" in body:
            return httpx.Response(200, json={"challenge": body["challenge"]})
        webhooks.put_nowait(body)
        return httpx.Response(200)

    bridge, app = make_bridge(
        tmp_path,
        node="mini",
        now=datetime(2026, 12, 19, tzinfo=UTC),
        record_free=True,
        webhook_transport=httpx.MockTransport(webhook),
        bearer_token=_TEST_BEARER,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        client = McpStreamableClient("/mcp", lambda: _TEST_BEARER, http, agent_uuid=str(AGENT))
        await _exercise_self_tools(client)
        with pytest.raises(McpRpcError, match="UUID"):
            _ = await client.rpc("events/subscribe", _event_params("not-a-UUID"))
        result = await client.rpc("events/subscribe", _event_params(str(AGENT).upper()))
        assert (
            result["id"] == (await client.rpc("events/subscribe", _event_params(str(AGENT))))["id"]
        )
        inbox_id = inbound(bridge.writes, "bridge-contract")
        stop = asyncio.Event()
        worker = asyncio.create_task(bridge.hub.run_webhook_worker(stop))
        try:
            delivered = await asyncio.wait_for(webhooks.get(), timeout=2)
        finally:
            stop.set()
            await worker
        assert _OBJ.validate_python(delivered["data"])["agent_uuid"] == str(AGENT)
        assert inbox_id in [message.id for message in await client.get_inbox()]
        assert await client.ack_inbox([inbox_id]) == 1
        assert await client.rpc("events/unsubscribe", _event_params(str(AGENT))) == {}
        assert not bridge.list_targets_for(str(AGENT))
        await client.close_session()
        assert client.session_id is None


async def test_client_binding_routes_validate_inbox_and_repeat_ack(tmp_path: Path) -> None:
    bridge, app = make_bridge(
        tmp_path,
        node="mini",
        now=datetime(2026, 12, 19, tzinfo=UTC),
        attached=True,
        bearer_token=_TEST_BEARER,
    )
    inbox_id = inbound(bridge.writes, "paired-contract")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        client = McpStreamableClient(
            "/mcp",
            lambda: _TEST_BEARER,
            http,
            agent_uuid=str(AGENT),
            binding_id="a" * 32,
            cascade_id="fixture-cascade",
            client_pairing="isolated-client-pairing-capability",
        )
        (message,) = await client.get_inbox()
        assert isinstance(message, ClientInboxMessage) and message.id == inbox_id
        await client.ack_client_inbox(inbox_id)
        await client.ack_client_inbox(inbox_id)
        assert await client.get_inbox() == []


@pytest.mark.parametrize("attached", [False, True])
async def test_inbox_hint_on_reconnect_reads_messages_committed_while_disconnected(
    tmp_path: Path, attached: bool
) -> None:
    bridge, app = make_bridge(
        tmp_path,
        node="mini",
        now=datetime(2026, 12, 19, tzinfo=UTC),
        attached=attached,
        record_free=not attached,
        bearer_token=_TEST_BEARER,
    )
    with serve_asgi(app) as url:
        async with httpx.AsyncClient(base_url=url) as http:
            client = McpStreamableClient(
                "/mcp",
                lambda: _TEST_BEARER,
                http,
                agent_uuid=str(AGENT),
                binding_id="a" * 32 if attached else None,
                cascade_id="fixture-cascade" if attached else None,
                client_pairing="isolated-client-pairing-capability" if attached else None,
            )
            async with aclosing(client.watch_inbox(str(AGENT))) as hints:
                await asyncio.wait_for(anext(hints), timeout=2)
                assert await client.get_inbox() == []

            inbox_id = inbound(bridge.writes, "arrived between connections")

            async with aclosing(client.watch_inbox(str(AGENT).upper())) as hints:
                await asyncio.wait_for(anext(hints), timeout=2)
                (message,) = await client.get_inbox()
                assert (
                    message.id == inbox_id
                    and message.content == "Ledger arrived between connections"
                )
