from __future__ import annotations

import asyncio
import base64
import hashlib
import json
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
from base.api_contracts.conversation.ask import AnswerQuestions
from base.api_contracts.conversation.live_timeline import LiveTimelineEntry, LiveTimelinePage
from base.api_contracts.external_bridge.wire import PAIRING_HEADER
from base.api_contracts.harness.values import AttachedRunStatus
from base.clock.tests.fakes import system_clock
from base.lm.harness.antigravity.rpc import AntigravityServer, HttpAgyConversationPort
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
)
from meiva_meta_harness.agent_host.invocation.agent_message_wire import AgentMessagePacket
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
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
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_chat import (
    AttachedCursorStaleError,
    attached_chat_page,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_inbox import (
    AttachedInbox,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
    ResolvedQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.attached_timeline_helpers import (
    assert_attached_timeline_rows,
    assert_private_attached_rows,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    FixtureSession,
    FixtureSessionDriver,
)
from meiva_meta_harness.browser_http.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    create_external_mcp_router,
)
from meiva_meta_harness.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.cluster.authority.tests.hosting_fixture import record_local
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts

_OBJ = TypeAdapter(dict[str, object])
OBJ = _OBJ
_TOKEN = "cross-host-wake-token-0123456789abcdef"  # noqa: S105
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


async def _unavailable_status(_cascade: str) -> AttachedRunStatus:
    return "unavailable"


def make_bridge(
    root: Path,
    *,
    node: str,
    now: datetime,
    webhook_transport: httpx.MockTransport | None = None,
    attached: bool = False,
    record_path: Path | None = None,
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
    status_reader = AttachedRunStatusReader(writes, _unavailable_status)
    client_inbox = AttachedInbox(writes, {AGENT}, hub, status_reader) if attached else None
    if client_inbox is not None:
        _install_binding(writes, record_path=record_path)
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
    auth = McpAuthService(
        AuthConfig(
            hashlib.sha256(bearer_token.encode()).hexdigest(), lambda: now, lambda: next(secrets)
        ),
        bridge,
    )
    app = FastAPI()
    app.include_router(
        create_external_mcp_router(
            auth,
            McpService(
                bridge,
                tools=mcp_tools(bridge.capabilities),
                hub=hub,
                client_inbox=client_inbox,
                allow_loopback_webhooks=True,
                resolve_host=lambda _h: ("93.184.216.34",),
            ),
            hub,
        )
    )
    return bridge, app


_PAIRING = "isolated-client-pairing-capability"
_BINDING = "a" * 32
_CASCADE = "fixture-cascade"


def _install_record_free(bridge: HostExternalMcpBridge) -> None:
    with bridge.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")


def _install_binding(writes: HostLocalWrites, *, record_path: Path | None) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            (
                _BINDING,
                hashlib.sha256(_PAIRING.encode()).digest(),
                _CASCADE,
                str(record_path or "/fixture/transcript_full.jsonl"),
            ),
        )


class _Homes:
    async def locate(self, agent: UUID) -> AgentHome:
        return AgentHome("mini" if agent == AGENT else "air")

    def forget(self, agent: UUID) -> None:
        del agent

    async def refresh(self) -> set[str]:
        return set()


async def client_call(
    http: httpx.AsyncClient, name: str, args: dict[str, object], *, pairing: str | None = _PAIRING
) -> dict[str, object]:
    headers = {} if pairing is None else {PAIRING_HEADER: pairing}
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


async def test_attached_identity_directory_is_connector_scoped(tmp_path: Path) -> None:
    now = datetime(2026, 12, 19, tzinfo=UTC)
    _bridge, app = make_bridge(tmp_path, node="mini", now=now, attached=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://mini.ts.net",
        headers={"Authorization": f"Bearer {_TOKEN}"},
    ) as client:
        for headers in ({}, {"X-Meiva-Agent-UUID": str(AGENT), "X-Meiva-Client-Pairing": _PAIRING}):
            for visible in (True, False):
                response = await client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "list_agents",
                            "arguments": {"display_to_user": visible},
                        },
                    },
                )
                assert response.status_code == 200
                result = _OBJ.validate_python(_OBJ.validate_json(response.content)["result"])
                assert result["isError"] is False
                row = {"uuid": str(AGENT), "alias": 405, "label": None}
                assert result["structuredContent"] == {
                    "agents": [row] if visible else [],
                    "next_cursor": None,
                    "total": int(visible),
                    "unavailable_hosts": [],
                }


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
    sent: list[str] = []

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        return (attached if packet.audience == "mini" else sender).receive(packet)

    def fake_app(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/SendUserCascadeMessage")
        payload = _OBJ.validate_json(request.content)
        assert payload["cascadeId"] == _CASCADE
        sent.append(str(payload["items"]))
        return httpx.Response(200, json={})

    stream_key = f"{AGENT}:{_BINDING}"
    queue = mini.hub.subscribe_stream(stream_key)
    _ = sender.enqueue(OTHER_AGENT, AGENT, key, "first")
    assert await sender.dispatch_pending(OTHER_AGENT, exchange) == 1
    assert await asyncio.wait_for(queue.get(), timeout=2) is None
    mini.hub.unsubscribe_stream(stream_key, queue)
    with pytest.raises(ClientOwnedError):
        _ = mini.delivery.request_cancel(AGENT, turn_id="attached-turn")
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
        assert (await client_call(mcp, "get_inbox", {}, pairing=None))["isError"] is True
        assert (await client_call(mcp, "get_inbox", scope, pairing="wrong"))["isError"] is True
        pulled = _OBJ.validate_python(
            (await client_call(mcp, "get_inbox", scope))["structuredContent"]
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
            (await client_call(mcp, "ack_inbox", ack))["structuredContent"]
        )
        assert result["acked"] == expected
        assert result["already_acked"] is (expected == 0)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for replacement in ("b" * 32, "c" * 32):
            _ = conn.execute("UPDATE host_client_binding SET binding_id=?", (replacement,))
    assert (await client_call(mcp, "get_inbox", scope))["isError"] is True
    assert (await client_call(mcp, "ack_inbox", ack))["isError"] is True
    gone = await mcp.get(
        "/mcp",
        params={"agent_uuid": str(AGENT), "binding_id": _BINDING},
        headers={"X-Meiva-Client-Pairing": _PAIRING},
    )
    assert gone.status_code == 403
    with pytest.raises(AttachedCursorStaleError):
        _ = await attached_chat_page(
            writes,
            AGENT,
            before=f"attached:{_BINDING}::0:0:0",
            limit=1,
            user="user",
            authorize=None,
            clock=lambda: datetime(2026, 12, 19, tzinfo=UTC),
        )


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


def _record_row(kind: str, body: str, offset: int, *, native: str | None = None) -> bytes:
    row: dict[str, object] = {
        "type": kind,
        "status": "DONE",
        "step_index": offset,
        "content": body,
        "created_at": f"2026-12-19T00:00:{offset:02d}Z",
        "tool_calls": [],
    }
    if native is not None:
        row["clientMessageId"] = native
    return (json.dumps(row) + "\n").encode()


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


def _publication_count(bridge: HostExternalMcpBridge) -> int:
    with bridge.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return TypeAdapter(tuple[int]).validate_python(
            conn.execute("SELECT count(*) FROM agent_publications").fetchone()
        )[0]


async def test_paired_ack_validates_and_replays_only_the_committed_receipt(tmp_path: Path) -> None:
    bridge, app = make_bridge(
        tmp_path, node="mini", now=datetime(2026, 12, 19, tzinfo=UTC), attached=True
    )
    receipt = {"provider": "antigravity", "native_key": "Native:Input#42"}
    inbox = inbound(bridge.writes, "receipt")
    ack_args: dict[str, object] = {
        "binding_id": _BINDING,
        "cascade_id": _CASCADE,
        "inbox_ids": [inbox],
        "receipt": receipt,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://isolated",
        headers={"Authorization": f"Bearer {_TOKEN}"},
    ) as mcp:
        for invalid in (
            {**receipt, "provider": "codex"},
            {**receipt, "native_key": ""},
            {**receipt, "native_key": "X" * 257},
            {**receipt, "native_key": "X\n"},
        ):
            rejected = await client_call(mcp, "ack_inbox", {**ack_args, "receipt": invalid})
            assert rejected["isError"] is True
        ack = await client_call(mcp, "ack_inbox", ack_args)
        assert ack["isError"] is False
        replay = await client_call(mcp, "ack_inbox", ack_args)
        assert _OBJ.validate_python(replay["structuredContent"])["already_acked"] is True
        different = await client_call(
            mcp, "ack_inbox", {**ack_args, "receipt": {**receipt, "native_key": "native:Input#42"}}
        )
        assert different["isError"] is True


async def test_scoped_explicit_publication_replays_by_visible_content(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    record.touch()
    receipt = {"provider": "antigravity", "native_key": "Native:Input#42"}
    now = datetime(2026, 12, 19, tzinfo=UTC)
    bridge, app = make_bridge(
        tmp_path / "host", node="mini", now=now, attached=True, record_path=record
    )
    scope: dict[str, object] = {"binding_id": _BINDING, "cascade_id": _CASCADE}
    inbox = inbound(bridge.writes, "explicit")
    arguments = {
        **scope,
        "inbox_id": inbox,
        "operation_key": "explicit",
        "receipt": receipt,
        "content": "Explicit answer",
        "suggestions": ["Continue"],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://isolated",
        headers={"Authorization": f"Bearer {_TOKEN}"},
    ) as mcp:
        assert (await client_call(mcp, "display_to_user", arguments))["isError"] is True
        ack_args = {**scope, "inbox_ids": [inbox], "receipt": receipt}
        ack = await client_call(mcp, "ack_inbox", ack_args)
        assert ack["isError"] is False

        accepted = await client_call(mcp, "display_to_user", arguments)
        assert accepted["isError"] is False
        payload = _OBJ.validate_python(accepted["structuredContent"])
        assert payload["publication_id"] == payload["display_id"]
        assert payload["content"] == "Explicit answer"
        assert payload["suggestions"] == ["Continue"]

        replayed = await client_call(
            mcp,
            "display_to_user",
            {**arguments, "content": "MEIVA_DISPLAY_TO_USER\nExplicit answer"},
        )
        assert replayed == accepted
        for change in (
            {"content": "Different answer"},
            {"suggestions": ["Different suggestion"]},
            {"receipt": {**receipt, "native_key": "native:Input#42"}},
        ):
            conflict = await client_call(mcp, "display_to_user", {**arguments, **change})
            assert conflict["isError"] is True

    assert _publication_count(bridge) == 1
    with bridge.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert conn.execute(
            "SELECT publication_id FROM agent_timeline_row WHERE publication_id IS NOT NULL"
        ).fetchall() == [(payload["publication_id"],)]


def _status_reader(
    writes: HostLocalWrites,
) -> tuple[AttachedRunStatusReader, list[str]]:
    reads: list[str] = []

    async def provider_status(cascade_id: str) -> AttachedRunStatus:
        reads.append(cascade_id)
        return "running"

    return AttachedRunStatusReader(writes, provider_status), reads


async def test_attached_chat_pages_watch_and_privacy(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    _ = record.write_bytes(
        _record_row("USER_INPUT", "Native private input", 1)
        + _record_row("PLANNER_RESPONSE", "Native private note", 2)
    )
    now = datetime(2026, 12, 19, tzinfo=UTC)
    bridge, app = make_bridge(
        tmp_path / "host", node="mini", now=now, attached=True, record_path=record
    )
    evaluate = AttachedInbox(
        bridge.writes,
        {AGENT},
        bridge.hub,
        AttachedRunStatusReader(bridge.writes, _unavailable_status),
    )
    status, reads = _status_reader(bridge.writes)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://isolated",
        headers={"Authorization": f"Bearer {_TOKEN}"},
    ) as mcp:
        assert (
            await client_call(
                mcp,
                "display_to_user",
                {"content": "Moved public body", "operation_key": "history"},
            )
        )["isError"] is False
    history_id = inbound(bridge.writes, "history")

    async def page(before: str | None, *, authorized: bool, limit: int = 1) -> LiveTimelinePage:
        payload = await attached_chat_page(
            bridge.writes,
            AGENT,
            before=before,
            limit=limit,
            user="user",
            authorize=(lambda _state: None) if authorized else None,
            clock=bridge.clock,
            read_status=status.read_current,
        )
        return LiveTimelinePage.model_validate_json(json.dumps(payload))

    first = await page(None, authorized=True)
    assert first.attached_run_status == "running" and first.next_cursor
    assert reads == [_CASCADE]
    with pytest.raises(AttachedCursorStaleError):
        _ = await page(first.next_cursor, authorized=False)
    cursor, entries = first.next_cursor, list(first.entries)
    while cursor is not None:
        older = await page(cursor, authorized=True)
        entries.extend(older.entries)
        cursor = older.next_cursor
    assert_attached_timeline_rows(entries)
    assert (
        next(
            entry
            for entry in entries
            if isinstance(entry, LiveTimelineEntry) and entry.inbox_id == history_id
        ).delivery
        == "steer"
    )
    sep = await page(None, authorized=False)
    assert sep.attached_run_status is None
    assert_private_attached_rows(sep.entries)
    assert _publication_count(bridge) == 1
    changed: asyncio.Queue[UUID] = asyncio.Queue()
    evaluate.notify = changed.put_nowait
    stop = asyncio.Event()
    watcher = asyncio.create_task(evaluate.watch_records(stop))
    try:
        assert await asyncio.wait_for(changed.get(), 2) == AGENT
        with record.open("ab") as stream:
            _ = stream.write(_record_row("USER_INPUT", "Independent change", 3))
        assert await asyncio.wait_for(changed.get(), 3) == AGENT
        refreshed = await page(None, authorized=True, limit=5)
        assert "Independent change" in [
            part.payload
            for entry in refreshed.entries
            if isinstance(entry, LiveTimelineEntry)
            for part in entry.native_items or ()
        ]
        replacement = record.with_suffix(".new")
        _ = replacement.write_bytes(record.read_bytes())
        _ = replacement.replace(record)
        with pytest.raises(AttachedCursorStaleError):
            _ = await page(first.next_cursor, authorized=True)
    finally:
        stop.set()
        evaluate.changed.set()
        await watcher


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
    _ = await bridge.create_subscription(
        str(AGENT),
        ("inbox.message_received",),
        "webhook",
        "https://hooks.example.test/mock",
        "whsec_" + base64.b64encode(b"x" * 32).decode(),
    )
    token = "fixture-access-token-0000000000000"  # noqa: S105
    bridge.store_token(
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        token_kind="access",  # noqa: S106 — token kind, not a credential
        client_id="fixture-oauth-client",
        scope="mcp",
        expires_at=now.timestamp() + 100,
        now=bridge.now_iso(),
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
        first = await client_call(mcp, "ask", args, pairing=None)
        assert first["isError"] is False
        assert (await client_call(mcp, "ask", args, pairing=None)) == first
        questions = _OBJ.validate_python(
            (await client_call(mcp, "list_open_questions", {}, pairing=None))["structuredContent"]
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
        pending = await client_call(mcp, "get_inbox", {}, pairing=None)
        assert pending["isError"] is False
        ack = await client_call(mcp, "ack_inbox", {"inbox_ids": [inbox_id]}, pairing=None)
        assert _OBJ.validate_python(ack["structuredContent"])["acked"] == 1
    with pytest.raises(ClientOwnedError):
        _ = bridge.delivery.request_cancel(AGENT, turn_id="record-free-turn")


async def test_paired_question_answer_hints_once(tmp_path: Path) -> None:
    now = datetime(2026, 12, 19, tzinfo=UTC)
    bridge, app = make_bridge(tmp_path, node="mini", now=now, attached=True)
    stream = f"{AGENT}:{_BINDING}"
    queue = bridge.hub.subscribe_stream(stream)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://isolated",
        headers={"Authorization": f"Bearer {_TOKEN}"},
    ) as mcp:
        args: dict[str, object] = {
            "questions": [{"title": "Is the fixture ready?", "type": "text"}],
            "operation_key": "ask-once",
        }
        assert (await client_call(mcp, "ask", args, pairing=None))["isError"] is True
        asked = await client_call(mcp, "ask", args)
        assert asked["isError"] is False
        ids = TypeAdapter(list[int]).validate_python(
            _OBJ.validate_python(asked["structuredContent"])["question_ids"]
        )
        (qid,) = ids
    questions = HostQuestions(bridge.writes, bridge.clock)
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
