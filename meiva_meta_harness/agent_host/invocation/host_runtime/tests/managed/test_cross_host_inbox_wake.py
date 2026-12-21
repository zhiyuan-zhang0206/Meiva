from __future__ import annotations

import asyncio
import base64
import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import jsonschema
import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.ask import AnswerQuestions, AskBatch
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_PULL,
    PAIRING_HEADER,
    AdmissionReceipt,
    BridgeAck,
    BridgeAckResult,
    BridgeBinding,
    BridgePage,
)
from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
)
from meiva_meta_harness.agent_host.invocation.agent_message_wire import AgentMessagePacket
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    ClientOwnedError,
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import mcp_tools
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    recorded_schedule_engine,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import ensure_host_db
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.service import (
    HostBridgeProtocol,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
    ResolvedQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    FixtureSession,
    FixtureSessionDriver,
)
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError, bridge_hint_key
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    create_external_mcp_router,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)

_OBJ = TypeAdapter(dict[str, object])
OBJ = _OBJ
_TOKEN = "cross-host-wake-token-0123456789abcdef"  # noqa: S105
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def make_bridge(
    root: Path,
    *,
    node: str,
    now: datetime,
    webhook_transport: httpx.MockTransport | None = None,
    attached: bool = False,
    record_free: bool = False,
    bearer_token: str = _TOKEN,
) -> tuple[HostExternalMcpBridge, FastAPI]:
    agents_dir = root / "agents"
    (agents_dir / str(AGENT)).mkdir(parents=True, exist_ok=True)
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            root / "host.db",
            CLUSTER,
            frozenset({"mini", "air"}),
            node,
            False,
            2,
            Lock(),
        ),
        lambda _p, _a: True,
        _NoWake(),
    )
    if node == "mini":
        writes.activate(AGENT)
        record_local(writes.node.host_db, writes.node.local_node, AGENT)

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
    status_reader = AttachedRunStatusReader(writes, lambda _agent: _SCOPE if attached else None)
    if attached:
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
        loop = asyncio.get_running_loop()

        def hint_client(agent: UUID) -> None:
            _ = loop.call_soon_threadsafe(hub.nudge, bridge_hint_key(agent))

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
        aliases=LegacyAgentAliases({405: AGENT}, {AGENT: 405}) if node == "mini" else None,
        delivery=DeliveryService(
            writes,
            system_clock(),
            FixtureSessionDriver(FixtureSession()),
            mint_selection=lambda: next(uuids).hex,
        ),
        projection=ProjectionReader(writes, now=lambda: now),
        attached_run_status=status_reader,
    )
    if record_free:
        _install_record_free(bridge)
        bridge.loop = asyncio.get_running_loop()
        bridge.writes = replace(writes, notify_delivery=bridge.inbox_committed)
    hub.on_gone = bridge.delete_subscription
    hub.on_delivered = bridge.record_notification_delivery
    auth = McpAuthService(
        AuthConfig(
            hashlib.sha256(bearer_token.encode()).hexdigest(), lambda: now, lambda: next(secrets)
        ),
        bridge,
    )
    app = FastAPI()
    if attached:
        app.include_router(create_bridge_router(HostBridgeProtocol(writes, _daemon, _pairing), hub))
    app.include_router(
        create_external_mcp_router(
            auth,
            McpService(
                bridge,
                tools=mcp_tools(bridge.capabilities),
                hub=hub,
                allow_loopback_webhooks=True,
                resolve_host=lambda _h: ("93.184.216.34",),
            ),
            hub,
        )
    )
    return bridge, app


_DAEMON_TOKEN = "fixture-daemon-token"  # noqa: S105
_PAIRING = "isolated-client-pairing-capability"
_SCOPE = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    generation=1,
    provider="antigravity",
    native_session_id="fixture-cascade",
)
_OAUTH_CLIENT = "fixture-oauth-client"


def _install_record_free(bridge: HostExternalMcpBridge) -> None:
    with bridge.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")


def oauth_token(bridge: HostExternalMcpBridge, *, wakeable: bool = False) -> str:
    token = "fixture-access-token-0000000000000"  # noqa: S105
    _ = bridge.register_client(
        _OAUTH_CLIENT, "Fixture", ("https://fixture.example.test/callback",), bridge.now_iso()
    )
    assert bridge.assign_client_agent(_OAUTH_CLIENT, str(AGENT))
    if wakeable:
        with bridge.open_db() as conn:
            _ = conn.execute(
                "UPDATE mcp_oauth_clients SET wakeability='wakeable' WHERE client_id=?",
                (_OAUTH_CLIENT,),
            )
    bridge.store_token(
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        token_kind="access",  # noqa: S106
        client_id=_OAUTH_CLIENT,
        scope="mcp",
        expires_at=bridge.clock().timestamp() + 100,
        now=bridge.now_iso(),
    )
    return token


def _daemon(token: str) -> str:
    if token != _DAEMON_TOKEN:
        raise BridgeRequestError(401, "invalid_daemon_token", "Fixture daemon unavailable")
    return "fixture-daemon"


def _pairing(binding: BridgeBinding, client: str, pairing: str) -> None:
    if (
        binding.model_dump(include=set(BridgeBinding.model_fields)) != _SCOPE.model_dump()
        or client != "fixture-daemon"
        or pairing != _PAIRING
    ):
        raise BridgeRequestError(403, "binding_denied", "Fixture Bridge binding unavailable")


class _Homes:
    async def locate(self, agent: UUID) -> AgentHome:
        return AgentHome("mini" if agent == AGENT else "air")

    def forget(self, agent: UUID) -> None:
        del agent

    async def refresh(self) -> set[str]:
        return set()


async def client_call(
    http: httpx.AsyncClient, name: str, args: dict[str, object]
) -> dict[str, object]:
    result = await http.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"caller": str(AGENT), **args}},
        },
    )
    assert result.status_code == 200
    return _OBJ.validate_python(_OBJ.validate_json(result.content)["result"])


async def _listed_event_payload_schema(mcp: httpx.AsyncClient) -> dict[str, object]:
    listed = await mcp.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 97, "method": "events/list", "params": {}},
    )
    assert listed.status_code == 200
    listed_result = _OBJ.validate_python(_OBJ.validate_json(listed.content)["result"])
    (event_desc,) = TypeAdapter(list[dict[str, object]]).validate_python(listed_result["events"])
    return _OBJ.validate_python(event_desc["payloadSchema"])


def _assert_record_free_webhook(
    body: dict[str, object],
    payload_schema: dict[str, object],
    inbox_id: int,
) -> None:
    data = _OBJ.validate_python(body["data"])
    jsonschema.validate(data, payload_schema)
    assert data["inbox_id"] == inbox_id
    assert data["agent_uuid"] == str(AGENT)
    assert data["agent_alias"] == 405
    assert data["from_principal"] == "user"
    assert "Ledger record-free" in str(data["content"])
    assert isinstance(data["created_at"], str) and data["created_at"]
    assert data["delivery"] == "steer"


async def test_attached_home_round_trip_and_scoped_ack(tmp_path: Path) -> None:
    now = datetime(2026, 12, 19, tzinfo=UTC)
    mini, app = make_bridge(tmp_path / "mini", node="mini", now=now, attached=True)
    air, _ = make_bridge(tmp_path / "air", node="air", now=now)
    (air.writes.node.agent_state_dir / str(OTHER_AGENT)).mkdir()
    air.writes.activate(OTHER_AGENT)
    record_local(air.writes.node.host_db, "air", OTHER_AGENT)
    sender = AgentMessageDelivery(air.writes, locator=_Homes())
    attached = AgentMessageDelivery(mini.writes, locator=_Homes())
    key = OperationKey("cross-peer")

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        return (attached if packet.audience == "mini" else sender).receive(packet)

    stream_key = bridge_hint_key(AGENT)
    queue = mini.hub.subscribe_stream(stream_key)
    _ = sender.enqueue(OTHER_AGENT, AGENT, key, "first")
    assert await sender.dispatch_pending(OTHER_AGENT, exchange) == 1
    assert await asyncio.wait_for(queue.get(), timeout=2) is None
    mini.hub.unsubscribe_stream(stream_key, queue)
    with pytest.raises(ClientOwnedError):
        _ = mini.delivery.request_cancel(AGENT, turn_id="attached-turn")
    _assert_rejects_invalid_attached_payloads(mini.writes)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
        headers={"Authorization": f"Bearer {_DAEMON_TOKEN}", PAIRING_HEADER: _PAIRING},
    ) as daemon:
        await _assert_daemon_inbox_round_trip(daemon)

    _ = attached.enqueue(AGENT, OTHER_AGENT, key, "return")
    assert await attached.dispatch_pending(AGENT, exchange) == 1
    with air.writes.local_turn_transaction(OTHER_AGENT, write=False) as (conn, _):
        (reply,) = read_inbound_facts(conn, OTHER_AGENT, after_id=0, limit=10)
    assert (reply.content, reply.receipt.principal.value) == ("return", f"agent:{AGENT}")


async def _assert_daemon_inbox_round_trip(daemon: httpx.AsyncClient) -> None:
    pull = _SCOPE.model_dump(mode="json")
    unknown = await daemon.post(BRIDGE_PULL, json=pull, headers={PAIRING_HEADER: "wrong"})
    assert unknown.status_code == 403
    page = await daemon.post(BRIDGE_PULL, json=pull)
    assert page.status_code == 200, page.text
    (item,) = BridgePage.model_validate_json(page.content).items
    assert "first" in item.content
    ack = BridgeAck(
        agent_uuid=_SCOPE.agent_uuid,
        binding_id=_SCOPE.binding_id,
        generation=_SCOPE.generation,
        provider=_SCOPE.provider,
        native_session_id=_SCOPE.native_session_id,
        inbox_id=item.inbox_id,
        operation_id=item.operation_id,
        content=item.content,
        receipt=AdmissionReceipt(provider="antigravity", native_key="cross-peer-native"),
    )
    for replay in (False, True):
        response = await daemon.post(BRIDGE_ACK, json=ack.model_dump(mode="json"))
        assert response.status_code == 200, response.text
        assert BridgeAckResult.model_validate_json(response.content).already_acked is replay
    response = await daemon.post(BRIDGE_PULL, json=pull)
    assert response.status_code == 200, response.text
    assert BridgePage.model_validate_json(response.content).items == []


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


def inbound(writes: HostLocalWrites, key: str) -> int:
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user"),
            OperationKey(key),
            "chat",
            f"Ledger {key}",
        )
    ).receipt.inbox_id


def _assert_delivery_facts(
    bridge: HostExternalMcpBridge,
    inbox_id: int,
    *,
    pulled: bool,
    consumed: bool,
) -> None:
    with bridge.open_db(read_only=True) as conn:
        observed = object_of(
            conn.execute(
                "SELECT webhook_delivered_at, pulled_at FROM mcp_inbox_observations "
                "WHERE client_id=? AND agent_uuid=? AND inbox_id=?",
                (_OAUTH_CLIENT, str(AGENT), inbox_id),
            ).fetchone
        )
    assert observed == (bridge.now_iso(), bridge.now_iso() if pulled else None)
    with bridge.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        ack = object_of(
            conn.execute(
                "SELECT 1 FROM host_client_inbox_ack WHERE inbox_id=?", (inbox_id,)
            ).fetchone
        )
    assert (ack is not None) is consumed


async def _assert_cloud_consumption(
    bridge: HostExternalMcpBridge,
    mcp: httpx.AsyncClient,
    inbox_id: int,
) -> None:
    _assert_delivery_facts(bridge, inbox_id, pulled=False, consumed=False)
    pending = await client_call(mcp, "get_inbox", {})
    assert pending["isError"] is False
    _assert_delivery_facts(bridge, inbox_id, pulled=True, consumed=False)
    ack = await client_call(mcp, "ack_inbox", {"inbox_ids": [inbox_id]})
    assert _OBJ.validate_python(ack["structuredContent"])["acked"] == 1
    _assert_delivery_facts(bridge, inbox_id, pulled=True, consumed=True)


async def test_record_free_oauth_question_replay_and_local_webhook(tmp_path: Path) -> None:
    webhooks: asyncio.Queue[bytes] = asyncio.Queue()

    def webhook(req: httpx.Request) -> httpx.Response:
        webhooks.put_nowait(req.content)
        return httpx.Response(200)

    now = datetime(2026, 12, 19, tzinfo=UTC)
    bridge, app = make_bridge(
        tmp_path,
        node="mini",
        now=now,
        record_free=True,
        webhook_transport=httpx.MockTransport(webhook),
    )
    token = oauth_token(bridge, wakeable=True)
    _ = await bridge.create_subscription(
        str(AGENT),
        ("inbox.message_received",),
        "webhook",
        "https://hooks.example.test/mock",
        "whsec_" + base64.b64encode(b"x" * 32).decode(),
        client_id=_OAUTH_CLIENT,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://isolated",
        headers={"Authorization": f"Bearer {token}"},
    ) as mcp:
        payload_schema = await _listed_event_payload_schema(mcp)
        args: dict[str, object] = {
            "operation_key": "legacy-ask",
            "questions": [
                {"title": "Confirm first", "type": "text"},
                {"title": "Confirm second", "type": "text"},
            ],
        }
        first = await client_call(mcp, "ask", args)
        assert first["isError"] is False
        assert (await client_call(mcp, "ask", args)) == first
        questions = _OBJ.validate_python(
            (await client_call(mcp, "list_open_questions", {}))["structuredContent"]
        )
        assert (
            len(TypeAdapter(list[dict[str, object]]).validate_python(questions["questions"])) == 2
        )
        inbox_id = inbound(bridge.writes, "record-free")
        assert inbox_id == inbound(bridge.writes, "record-free")
        stop = asyncio.Event()
        worker = asyncio.create_task(bridge.hub.run_webhook_worker(stop))
        try:
            body = _OBJ.validate_json(await asyncio.wait_for(webhooks.get(), 2))
        finally:
            stop.set()
            await worker
        _assert_record_free_webhook(body, payload_schema, inbox_id)
        assert webhooks.empty()
        await _assert_cloud_consumption(bridge, mcp, inbox_id)
    with pytest.raises(ClientOwnedError):
        _ = bridge.delivery.request_cancel(AGENT, turn_id="record-free-turn")


async def test_bridge_question_answer_hints_once(tmp_path: Path) -> None:
    now = datetime(2026, 12, 19, tzinfo=UTC)
    bridge, _app = make_bridge(tmp_path, node="mini", now=now, attached=True)
    stream = bridge_hint_key(AGENT)
    queue = bridge.hub.subscribe_stream(stream)
    questions = HostQuestions(bridge.writes, bridge.clock)
    ask = AskBatch.model_validate(
        {"questions": [{"title": "Is the fixture ready?", "question": {"type": "text"}}]}
    )
    (qid,) = questions.ask(AGENT, ask, OperationKey("ask-once"), lambda _conn: None).ids
    answer = AnswerQuestions.model_validate(
        {"expected_ids": [qid], "results": [{"id": qid, "reply": "yes"}]}
    )
    for inserted in (True, False):
        result = questions.answer(
            AGENT,
            answer,
            OperationKey("answer-once"),
            OriginPrincipal("user"),
            lambda _state: None,
        )
        assert isinstance(result, ResolvedQuestions) and result.inserted is inserted
        if inserted:
            assert await asyncio.wait_for(queue.get(), 2) is None
    await asyncio.sleep(0)
    assert queue.empty()
    bridge.hub.unsubscribe_stream(stream, queue)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app),
        base_url="https://test",
        headers={"Authorization": f"Bearer {_DAEMON_TOKEN}", PAIRING_HEADER: _PAIRING},
    ) as daemon:
        page = await daemon.post(BRIDGE_PULL, json=_SCOPE.model_dump(mode="json"))
    assert page.status_code == 200, page.text
    (item,) = BridgePage.model_validate_json(page.content).items
    assert item.content == (
        "<system_note>\n"
        "Reply from the human:\n\n"
        'Re: question #1 "Is the fixture ready?"\n\nAnswer: yes'
        "\n</system_note>"
    )
