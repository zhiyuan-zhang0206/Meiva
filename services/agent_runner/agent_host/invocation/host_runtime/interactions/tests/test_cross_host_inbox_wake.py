from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_facts
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_link,
    signed_membership,
    signed_origin,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, body_digest
from base.cluster.authority.tests.hosting_fixture import record_local
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import AntigravityServer, HttpAgyConversationPort
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
)
from services.agent_runner.agent_host.invocation.agent_message_wire import AgentMessagePacket
from services.agent_runner.agent_host.invocation.host_local import (
    ClientOwnedError,
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    recorded_schedule_engine,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    HostSyncClient,
    PeerSyncTarget,
    ensure_host_db,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_http import (
    ExternalWatch,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_inbox import (
    AttachedInbox,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    create_external_mcp_router,
    sign_webhook_payload,
)

_OBJ = TypeAdapter(dict[str, object])
OBJ = _OBJ
_TOKEN = "cross-host-wake-token-0123456789abcdef"  # noqa: S105
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _make_bridge(
    root: Path,
    *,
    node: str,
    now: datetime,
    webhook_transport: httpx.MockTransport | None = None,
    attached: bool = False,
) -> tuple[HostExternalMcpBridge, FastAPI]:
    agents_dir = root / "agents"
    (agents_dir / str(AGENT)).mkdir(parents=True, exist_ok=True)
    genesis_doc = signed_membership()
    genesis = body_digest(genesis_doc.signing_bytes())
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            root / "node.db",
            MembershipLog(CLUSTER, public_key(KEYS["operator"]), genesis),
            node,
            False,
            2,
            Lock(),
        ),
        lambda _p, _a: True,
        _NoWake(),
    )
    writes.append_membership(genesis_doc)
    if node == "mini":
        writes.activate(AGENT, (signed_origin("mini"),))
        record_local(writes.node.node_database, writes.node.local_node, AGENT)

    async def no_turn(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("not expected")

    uuid_start = 100 if node == "mini" else 120
    uuids = iter(
        UUID(f"0190a000-0000-7000-8000-{i:012d}") for i in range(uuid_start, uuid_start + 20)
    )
    secrets = iter(f"fixture-sec-{i:028d}" for i in range(1, 20))
    http_client = (
        None
        if webhook_transport is None
        else httpx.AsyncClient(transport=webhook_transport, timeout=5.0)
    )
    hub = EventHub(
        clock=lambda: now,
        http_client=http_client,
        allow_loopback_webhooks=True,
        resolve_host=lambda _h: ("93.184.216.34",),
        retry_base_s=0.01,
        mint_secret=lambda: next(secrets),
    )
    client_inbox = AttachedInbox(writes, {AGENT}, hub) if attached else None
    if client_inbox is not None:
        _install_binding(writes)
        loop = asyncio.get_running_loop()

        def hint_client(agent: UUID) -> None:
            client_inbox.hint(agent, loop)

        writes = replace(writes, hint_client=hint_client)
    bridge = HostExternalMcpBridge(
        host_db_path=ensure_host_db(root / "state"),
        schedule_engine=recorded_schedule_engine(
            ensure_host_db(root / "state"), root / "state", lambda: now
        ),
        default_timezone="UTC",
        local_node=node,
        darwin=False,
        clock=lambda: now,
        allocate_uuid=lambda: next(uuids),
        hub=hub,
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE} if node == "mini" else {},
        aliases=LegacyAgentAliases("a" * 64, {405: AGENT}, {AGENT: 405})
        if node == "mini"
        else None,
        turns=HostTurnExecutor(writes, no_turn, lambda: now),
        external_watch=ExternalWatch("a" * 32),
    )
    hub.on_gone = bridge.delete_subscription
    auth = McpAuthService(
        AuthConfig(_TOKEN_DIGEST, lambda: now, lambda: next(secrets)),
        bridge,
    )
    app = FastAPI()
    app.include_router(
        create_external_mcp_router(
            auth,
            McpService(
                bridge,
                hub=hub,
                client_inbox=client_inbox,
                allow_loopback_webhooks=True,
                resolve_host=lambda _h: ("93.184.216.34",),
            ),
            hub,
        )
    )
    return bridge, app


async def _register_and_subscribe(
    air_app: FastAPI, *, secret: str, url: str
) -> tuple[str, dict[str, object]]:
    async with httpx.AsyncClient(
        base_url="https://air.ts.net",
        transport=httpx.ASGITransport(app=air_app),
        headers={"Authorization": f"Bearer {_TOKEN}"},
    ) as mcp_client:
        init = await mcp_client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        )
        sess_hdrs = {
            "Authorization": f"Bearer {_TOKEN}",
            "Mcp-Session-Id": init.headers["mcp-session-id"],
        }
        claimed = await mcp_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "register_agent",
                    "arguments": {"label": "Air Bridge"},
                },
            },
            headers=sess_hdrs,
        )
        ext_uuid = str(
            _OBJ.validate_python(
                _OBJ.validate_python(claimed.json()["result"])["structuredContent"]
            )["uuid"]
        )
        sub_resp = await mcp_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "events/subscribe",
                "params": {
                    "name": "inbox.message_received",
                    "arguments": {"agent_uuid": ext_uuid},
                    "delivery": {"mode": "webhook", "url": url, "secret": secret},
                },
            },
            headers=sess_hdrs,
        )
        sub_json = _OBJ.validate_python(sub_resp.json())
        assert "result" in sub_json
        return ext_uuid, _OBJ.validate_python(sub_json["result"])


def _make_sync_clients(
    mini_bridge: HostExternalMcpBridge,
    air_bridge: HostExternalMcpBridge,
    sync_http: httpx.AsyncClient,
    now: datetime,
) -> tuple[HostSyncClient, HostSyncClient]:
    mini_sync = HostSyncClient(
        db_path=mini_bridge.host_db_path,
        local_host="mini",
        peers=(PeerSyncTarget("air", httpx.URL("http://air.ts.net:18282")),),
        client=sync_http,
        clock=lambda: now,
        on_external_inbox=mini_bridge.on_synced_external_inbox,
    )
    air_sync = HostSyncClient(
        db_path=air_bridge.host_db_path,
        local_host="air",
        peers=(PeerSyncTarget("mini", httpx.URL("http://mini.ts.net:18282")),),
        client=sync_http,
        clock=lambda: now,
        on_external_inbox=air_bridge.on_synced_external_inbox,
    )
    return mini_sync, air_sync


async def _verify_sync_wake_and_no_duplicates(
    mini_bridge: HostExternalMcpBridge,
    air_bridge: HostExternalMcpBridge,
    mini_sync: HostSyncClient,
    air_sync: HostSyncClient,
    *,
    ext_uuid: str,
    secret: str,
    webhook_hits: list[tuple[dict[str, str], bytes]],
    webhook_done: asyncio.Event,
) -> None:
    _ = await mini_sync.sync_all_once()
    ext_on_mini = mini_bridge.resolve_external(ext_uuid)
    assert ext_on_mini is not None
    sender = await mini_bridge.register_agent("Bridge sender")
    sender_uuid = str(sender["uuid"])
    _ = await mini_bridge.send_message(
        ext_uuid,
        "Cross-host wake ping",
        from_agent_uuid=sender_uuid,
        operation_key="cross-wake-1",
    )
    sender_principal = f"agent:{sender_uuid}"
    (local_event,) = mini_bridge.hub.poll_since(ext_uuid, after_id=0)
    assert local_event.payload["from_principal"] == sender_principal
    _key, sse_queue = air_bridge.hub.subscribe_stream(ext_uuid)
    try:
        watch_before = await air_bridge.external_watch.wait(UUID(ext_uuid), None)
        _ = await air_sync.sync_all_once()
        sse_event = await asyncio.wait_for(sse_queue.get(), timeout=2.0)
        assert sse_event.payload["content"] == "Cross-host wake ping"
        assert sse_event.payload["agent_alias"] == ext_on_mini.alias
        assert sse_event.payload["from_principal"] == sender_principal
        (received,) = await air_bridge.get_inbox(ext_uuid, unread_only=True, after_id=0, limit=1)
        assert received["from_principal"] == sender_principal

        _ = await asyncio.wait_for(webhook_done.wait(), timeout=2.0)
        wh_hdrs, wh_body = webhook_hits[0]
        assert wh_hdrs["webhook-signature"] == sign_webhook_payload(
            secret, wh_hdrs["webhook-id"], wh_hdrs["webhook-timestamp"], wh_body
        )
        notification = _OBJ.validate_json(wh_body)
        assert notification["name"] == "inbox.message_received"
        assert _OBJ.validate_python(notification["data"])["from_principal"] == sender_principal
        watch_after = await air_bridge.external_watch.wait(UUID(ext_uuid), watch_before.cursor)
        assert watch_after.events

        _ = await air_bridge.ack_inbox(ext_uuid, [int(str(sse_event.payload["inbox_id"]))])
        _ = await mini_sync.sync_all_once()
        _ = await air_sync.sync_all_once()
        await asyncio.sleep(0.05)
        assert sse_queue.empty() and len(webhook_hits) == 1
    finally:
        air_bridge.hub.unsubscribe_stream(_key, sse_queue)


async def test_cross_host_sync_wakes_event_hub_sse_and_webhook_without_duplicates(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    webhook_hits: list[tuple[dict[str, str], bytes]] = []
    webhook_done = asyncio.Event()

    def webhook_handler(request: httpx.Request) -> httpx.Response:
        parsed = object_of(json.loads, request.content.decode("utf-8"))
        if is_object_dict(parsed) and parsed.get("type") == "verification":
            return httpx.Response(200, json={"challenge": parsed["challenge"]})
        webhook_hits.append((dict(request.headers), request.content))
        webhook_done.set()
        return httpx.Response(202)

    mini_bridge, _mini_app = _make_bridge(tmp_path / "mini", node="mini", now=now)
    air_bridge, air_app = _make_bridge(
        tmp_path / "air",
        node="air",
        now=now,
        webhook_transport=httpx.MockTransport(webhook_handler),
    )
    mini_route, air_route = mini_bridge.sync_route(), air_bridge.sync_route()
    secret = "whsec_" + base64.b64encode(b"cross-host-secret-0123456789abcd").decode("ascii")
    stop = asyncio.Event()
    worker = asyncio.create_task(air_bridge.hub.run_webhook_worker(stop))
    try:
        ext_uuid, _ = await _register_and_subscribe(
            air_app, secret=secret, url="https://hooks.example.com/cross"
        )

        async def peer_transport(request: httpx.Request) -> httpx.Response:
            route = mini_route if request.url.host == "mini.ts.net" else air_route
            status, body, ctype = await route.handler(request.content)
            return httpx.Response(
                status, stream=httpx.ByteStream(body), headers={"Content-Type": ctype}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(peer_transport)) as sync_http:
            mini_sync, air_sync = _make_sync_clients(mini_bridge, air_bridge, sync_http, now)
            await _verify_sync_wake_and_no_duplicates(
                mini_bridge,
                air_bridge,
                mini_sync,
                air_sync,
                ext_uuid=ext_uuid,
                secret=secret,
                webhook_hits=webhook_hits,
                webhook_done=webhook_done,
            )
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await worker


async def test_bridge_webhook_dispatch_through_mcp_router(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    captured: list[tuple[dict[str, str], bytes]] = []
    delivered = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = object_of(json.loads, request.content.decode("utf-8"))
        if is_object_dict(parsed) and parsed.get("type") == "verification":
            return httpx.Response(200, json={"challenge": parsed["challenge"]})
        captured.append((dict(request.headers), request.content))
        delivered.set()
        return httpx.Response(202, json={"ok": True})

    bridge, app = _make_bridge(
        tmp_path,
        node="mini",
        now=now,
        webhook_transport=httpx.MockTransport(handler),
    )
    secret = "whsec_" + base64.b64encode(hashlib.sha256(b"hook-secret").digest()).decode("ascii")
    stop = asyncio.Event()
    worker = asyncio.create_task(bridge.hub.run_webhook_worker(stop))
    try:
        async with httpx.AsyncClient(
            base_url="https://mini.ts.net",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {_TOKEN}"},
        ) as client:
            init = await client.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}
            )
            hdrs = {
                "Authorization": f"Bearer {_TOKEN}",
                "Mcp-Session-Id": init.headers["mcp-session-id"],
            }
            claimed = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "register_agent",
                        "arguments": {"label": "Duet"},
                    },
                },
                headers=hdrs,
            )
            identity = OBJ.validate_python(
                OBJ.validate_python(claimed.json()["result"])["structuredContent"]
            )
            alias = identity["alias"]
            assert isinstance(alias, int)
            sub_resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "events/subscribe",
                    "params": {
                        "name": "inbox.message_received",
                        "arguments": {"agent_uuid": identity["uuid"]},
                        "delivery": {
                            "mode": "webhook",
                            "url": "https://hooks.example.com/meiva",
                            "secret": secret,
                        },
                    },
                },
                headers=hdrs,
            )
            sub_res = OBJ.validate_python(sub_resp.json()["result"])
            assert str(sub_res["id"]).startswith("sub_")
            assert (
                bridge.deliver_to_external(
                    alias,
                    OriginPrincipal(f"agent:{AGENT}"),
                    "Webhook ok",
                    OperationKey("wh-inbox-1"),
                )
                is not None
            )
            _ = await asyncio.wait_for(delivered.wait(), timeout=2.0)
            assert len(captured) == 1
            wh_hdrs, body = captured[0]
            assert wh_hdrs["x-mcp-subscription-id"] == sub_res["id"]
            assert wh_hdrs["webhook-signature"] == sign_webhook_payload(
                secret, wh_hdrs["webhook-id"], wh_hdrs["webhook-timestamp"], body
            )
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await worker


def test_an_outbox_message_for_an_external_agent_lands_in_its_inbox(tmp_path: Path) -> None:
    bridge, _ = _make_bridge(tmp_path, node="mini", now=datetime(2026, 1, 1, tzinfo=UTC))
    with bridge.open_db() as conn:
        ext = bridge.store.register_agent(
            conn,
            label="Air Bridge",
            connected_host="air",
            now=bridge.now_iso(),
            allocate_uuid=lambda: str(UUID(int=77)),
        )
    sender, key = OriginPrincipal(f"agent:{AGENT}"), OperationKey("outbox-1")
    inbox_id = bridge.deliver_to_external(UUID(ext.uuid), sender, "from the outbox", key)
    # A retry of the same message is the same inbox row.
    assert bridge.deliver_to_external(UUID(ext.uuid), sender, "again", key) == inbox_id
    with bridge.open_db(read_only=True) as conn:
        items = bridge.store.read_inbox(conn, ext.uuid)
    assert [(i.id, i.content, i.from_alias) for i in items] == [(inbox_id, "from the outbox", 405)]
    assert bridge.deliver_to_external(UUID(int=9), sender, "nobody", key) is None


_PAIRING = "isolated-client-pairing-capability"
_BINDING = "a" * 32
_CASCADE = "fixture-cascade"


def _install_binding(writes: HostLocalWrites) -> None:
    schema = Path(__file__).resolve().parents[7] / "db" / "schema.sql"
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for ddl in schema.read_text(encoding="utf-8").split(";"):
            if ddl.strip():
                _ = conn.execute(ddl)
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            (
                _BINDING,
                hashlib.sha256(_PAIRING.encode()).digest(),
                _CASCADE,
                "/fixture/transcript_full.jsonl",
            ),
        )


class _Homes:
    async def locate(self, agent: UUID) -> AgentHome:
        return AgentHome("mini" if agent == AGENT else "air")

    def forget(self, agent: UUID) -> None:
        del agent

    async def refresh(self) -> set[str]:
        return set()


async def _client_call(
    http: httpx.AsyncClient, name: str, args: dict[str, object], *, pairing: str | None = _PAIRING
) -> dict[str, object]:
    headers = {} if pairing is None else {"X-Meiva-Client-Pairing": pairing}
    result = await http.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"caller": str(AGENT), **args}},
        },
    )
    assert result.status_code == 200
    return _OBJ.validate_python(_OBJ.validate_json(result.content)["result"])


async def test_attached_home_round_trip_and_scoped_ack(tmp_path: Path) -> None:
    now = datetime(2026, 12, 19, tzinfo=UTC)
    mini, app = _make_bridge(tmp_path / "mini", node="mini", now=now, attached=True)
    air, _ = _make_bridge(tmp_path / "air", node="air", now=now)
    origin = signed_link(
        index=0, host="air", kind=LinkKind.ORIGIN, previous=None, signer=OPERATOR, agent=OTHER_AGENT
    )
    (air.writes.node.agent_state_dir / str(OTHER_AGENT)).mkdir()
    air.writes.activate(OTHER_AGENT, (origin,))
    record_local(air.writes.node.node_database, "air", OTHER_AGENT)
    sender = AgentMessageDelivery(air.writes, locator=_Homes())
    attached = AgentMessageDelivery(mini.writes, locator=_Homes())
    key = OperationKey("cross-peer")
    sent: list[str] = []

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        return (attached if packet.audience == "mini" else sender).receive(packet)

    def fake_app(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/SendUserCascadeMessage")
        payload = _OBJ.validate_json(request.content)
        assert payload["cascadeId"] == _CASCADE
        sent.append(str(payload["items"]))
        return httpx.Response(200, json={})

    stream_key, queue = mini.hub.subscribe_stream(f"{AGENT}:{_BINDING}", coalesce=True)
    _ = sender.enqueue(OTHER_AGENT, AGENT, key, "first")
    assert await sender.dispatch_pending(OTHER_AGENT, exchange) == 1
    hint = await asyncio.wait_for(queue.get(), timeout=2)
    assert hint.event_type == "inbox_hint" and hint.payload == {}
    assert not mini.hub.poll_since(None)
    mini.hub.unsubscribe_stream(stream_key, queue)
    assert await mini.turns.run_next(AGENT) is None
    with pytest.raises(ClientOwnedError):
        _ = mini.turns.request_cancel(AGENT, 1)
    _assert_rejects_invalid_attached_payloads(mini.writes)

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {_TOKEN}"},
        ) as mcp,
        httpx.AsyncClient(transport=httpx.MockTransport(fake_app)) as app_http,
    ):
        scope: dict[str, object] = {"binding_id": _BINDING, "cascade_id": _CASCADE}
        assert (await _client_call(mcp, "get_inbox", {}, pairing=None))["isError"] is True
        assert (await _client_call(mcp, "get_inbox", scope, pairing="wrong"))["isError"] is True
        pulled = _OBJ.validate_python(
            (await _client_call(mcp, "get_inbox", scope))["structuredContent"]
        )
        (item,) = TypeAdapter(list[dict[str, str | int]]).validate_python(pulled["messages"])
        text = str(item["content"])
        assert "first" in text
        port = HttpAgyConversationPort(
            server=AntigravityServer("app:1234", "csrf"), http_client=app_http
        )
        _ = await port.send_user_message(
            _CASCADE, text, client_message_id=str(item["operation_id"])
        )
        assert sent == [str([{"text": text}])]
        await _assert_scoped_ack(mcp, mini.writes, scope, int(item["id"]))

    _ = attached.enqueue(AGENT, OTHER_AGENT, key, "return")
    assert await attached.dispatch_pending(AGENT, exchange) == 1
    with air.writes.local_turn_transaction(OTHER_AGENT, write=False) as (conn, _):
        (reply,) = read_inbound_facts(conn, OTHER_AGENT, after_id=0, limit=10)
    assert (reply.content, reply.receipt.principal.value) == ("return", f"agent:{AGENT}")


async def _assert_scoped_ack(
    mcp: httpx.AsyncClient, writes: HostLocalWrites, scope: dict[str, object], inbox_id: int
) -> None:
    ack = {**scope, "inbox_ids": [inbox_id]}
    for expected in (1, 0):
        result = _OBJ.validate_python(
            (await _client_call(mcp, "ack_inbox", ack))["structuredContent"]
        )
        assert result["acked"] == expected
        assert result["already_acked"] is (expected == 0)
    stream = await mcp.get(
        "/mcp",
        params={"agent_uuid": str(AGENT), "binding_id": _BINDING, "once": "1"},
        headers={"X-Meiva-Client-Pairing": _PAIRING},
    )
    assert (stream.status_code, stream.text) == (200, ": subscribed\n\n")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for replacement in ("b" * 32, "c" * 32):
            _ = conn.execute("UPDATE host_client_binding SET binding_id=?", (replacement,))
    assert (await _client_call(mcp, "get_inbox", scope))["isError"] is True
    assert (await _client_call(mcp, "ack_inbox", ack))["isError"] is True
    gone = await mcp.get(
        "/mcp",
        params={"agent_uuid": str(AGENT), "binding_id": _BINDING},
        headers={"X-Meiva-Client-Pairing": _PAIRING},
    )
    assert gone.status_code == 403


def _assert_rejects_invalid_attached_payloads(writes: HostLocalWrites) -> None:
    for payload in ('{"attachments":[{}]}', '{"quote":{}}', '{"source":"invalid"}'):
        with pytest.raises(ValueError):
            _ = writes.accept(
                InboundRequest(
                    AGENT,
                    OriginPrincipal(f"agent:{OTHER_AGENT}"),
                    OperationKey("invalid-payload"),
                    "chat",
                    "invalid payload fixture",
                    payload,
                )
            )
