from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import cast
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, Response
from pydantic import TypeAdapter

from base.agents.inbox.host_write import OperationKey, OriginPrincipal, machine_schedule_principal
from base.agents.incarnation.host_sdk import (
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import AgentRoster
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, AgentNumbering, body_digest
from base.cluster.authority.tests.hosting_fixture import record_hosts, record_local
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
    apply_external_runtime_overrides,
)
from services.agent_runner.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedSink,
    recorded_schedule_engine,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    NodeConfig,
    PeerConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    AgentSummaryInput,
    ensure_host_db,
    host_db_connection,
    upsert_local_agent_summary,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
    build_external_mcp_router,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.external_mcp_ops import (
    HostDeliverFn,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_calls import (
    AgentPeerCalls,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from services.agent_runner.agent_host.invocation.host_runtime.routes import (
    LocalRoutes,
    local_operator_routes,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.browser_http.app import create_browser_app
from services.agent_runner.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    create_external_mcp_router,
)

_OBJ = TypeAdapter(dict[str, object])
_ROWS = TypeAdapter(list[dict[str, object]])
_INTS = TypeAdapter(list[int])
_TOKEN = hashlib.sha256(b"bridge-fixture-token").hexdigest()
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _build_config(base: Path, *, with_peer: bool = False) -> tuple[Path, Path, NodeConfig, str]:
    home, user_home, ws_root, parent_ws = (
        base / "host",
        base / "user",
        base / "child",
        base / "parent",
    )
    for d in (home, user_home / ".claude", user_home / ".codex", ws_root, parent_ws):
        d.mkdir(parents=True, mode=0o700)
    key_file = home / "node-key"
    _ = key_file.write_text(KEYS["mini"].private_bytes_raw().hex())
    key_file.chmod(0o600)
    membership = replace(
        signed_membership(), agent_numbering=AgentNumbering("a" * 64, 100, (("mini", 0),))
    ).signing_bytes()
    genesis, origin, exe = (
        body_digest(membership),
        signed_origin("mini"),
        Path("/usr/bin/false").resolve(),
    )
    parent_doc = SignedDocument(
        payload=origin.signing_bytes().decode(), signature=origin.signature.hex()
    )
    member_doc = SignedDocument(
        payload=membership.decode(), signature=KEYS[OPERATOR].sign(membership).hex()
    )
    peer = (
        PeerConfig(
            port=18282,
            node_key_file=key_file,
            cluster_token_file=key_file.with_name("cluster-token"),
            endpoints={"air": "http://127.0.0.1:18282"},
        )
        if with_peer
        else None
    )
    cfg = NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS[OPERATOR]).hex(),
        genesis_digest=genesis,
        membership=[member_doc],
        agents=[
            AgentConfig(agent=AGENT, workspace=parent_ws, activate=True, placement=[parent_doc])
        ],
        claude=exe,
        codex=exe,
        antigravity=exe,
        workspace_root=ws_root,
        node_key_file=key_file,
        peer=peer,
        enable_sdk=True,
        port=18281,
        local_token_file=home / "token",
    )
    return home, user_home, cfg, genesis


def setup_bridge_app(
    tmp_path: Path,
    *,
    webhook_transport: httpx.MockTransport | None = None,
    memory_root: Path | None = None,
    with_peer: bool = False,
) -> tuple[FastAPI, HostExternalMcpBridge, list[AgentConfig]]:
    home, user_home, config, genesis = _build_config(tmp_path, with_peer=with_peer)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    state = prepare_managed_birth(
        config,
        registry=HostRegistry(home.resolve(), darwin=False, now=lambda: now),
        uid=os.geteuid(),
        user_home=user_home,
    )
    assert state is not None
    agents_dir = home / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    known = {
        OriginPrincipal(f"operator:{CLUSTER}"),
        OriginPrincipal(f"agent:{AGENT}"),
        machine_schedule_principal("mini"),
    }
    active: set[UUID] = set()
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            agents_dir.parent / "node.db",
            MembershipLog(CLUSTER, public_key(KEYS[OPERATOR]), genesis),
            "mini",
            False,
            2,
            Lock(),
        ),
        lambda p, a: a in active and (p in known or p.value.startswith("external:")),
        _NoWake(),
    )
    record_hosts(
        writes.node.node_database, "mini", *(entry.chain()[-1] for entry in state.config.agents)
    )
    provisioned = provision(writes, state.config, home=home, user_home=user_home)
    active.update(provisioned.local_agents)
    roster: dict[UUID, Harness] = {AGENT: Harness.CLAUDE_CODE}
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        _ = ensure_placement_directory(writes, entry.agent)
        writes.activate(entry.agent, entry.chain())
        record_local(writes.node.node_database, writes.node.local_node, entry.agent)
        roster[entry.agent] = entry.harness
        known.add(OriginPrincipal(f"agent:{entry.agent}"))
        active.add(entry.agent)
        registered.append(entry)

    uuids = iter(UUID(f"01900000-0000-7000-8000-{i:012d}") for i in range(500, 580))
    secrets_iter = iter(f"fixture-secret-{i:032d}" for i in range(1, 50))
    birth = ManagedBirthService(
        state,
        writes,
        provisioned.trust,
        provisioned.aliases,
        lambda: now,
        lambda: next(uuids),
        register,
        asyncio.Event(),
        active=active,
    )

    async def default_exec(turn: HostTurnInput) -> HostTurnResult:
        return HostTurnResult(
            harness="claude_code",
            session_id="s1",
            provider_turn_id=turn.inbound.content,
            evidence_ref="ev",
            reply_ref="rep",
        )

    hub = EventHub(
        clock=lambda: now,
        http_client=(
            None
            if webhook_transport is None
            else httpx.AsyncClient(transport=webhook_transport, timeout=5.0)
        ),
        allow_loopback_webhooks=True,
        resolve_host=lambda _h: ("93.184.216.34",),
        retry_base_s=0.01,
        mint_secret=lambda: next(secrets_iter),
    )
    bridge = HostExternalMcpBridge(
        host_db_path=ensure_host_db(home / "state"),
        schedule_engine=recorded_schedule_engine(
            ensure_host_db(home / "state"), home / "state", lambda: now
        ),
        default_timezone="UTC",
        local_node="mini",
        darwin=False,
        clock=lambda: now,
        allocate_uuid=lambda: next(uuids),
        hub=hub,
        writes=writes,
        provider_roster=roster,
        aliases=LegacyAgentAliases("a" * 64, {405: AGENT}, {AGENT: 405}),
        turns=HostTurnExecutor(writes, default_exec, lambda: now),
        birth_service=birth,
        memory_root=memory_root,
    )
    hub.on_gone = bridge.delete_subscription
    auth = McpAuthService(
        AuthConfig(
            gateway_token_digest=_TOKEN_DIGEST,
            clock=lambda: now,
            mint_secret=lambda: next(secrets_iter),
        ),
        bridge,
    )
    app = FastAPI()
    app.include_router(
        create_external_mcp_router(
            auth,
            McpService(
                bridge,
                hub=hub,
                allow_loopback_webhooks=True,
                resolve_host=lambda _h: ("93.184.216.34",),
            ),
            hub,
        )
    )
    return app, bridge, registered


async def _mcp_rpc(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, object],
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, object]:
    resp = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return _OBJ.validate_python(_OBJ.validate_python(resp.json())["result"])


async def _init_session(client: httpx.AsyncClient) -> None:
    hdrs = {"Authorization": f"Bearer {_TOKEN}"}
    resp = await client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=hdrs
    )
    assert resp.status_code == 200, resp.text
    client.headers.update({**hdrs, "Mcp-Session-Id": resp.headers["mcp-session-id"]})


async def tool_call(
    client: httpx.AsyncClient,
    name: str,
    arguments: Mapping[str, object],
    *,
    headers: dict[str, str] | None = None,
    expect_error: bool = False,
) -> dict[str, object]:
    result = await _mcp_rpc(
        client, "tools/call", {"name": name, "arguments": dict(arguments)}, headers=headers
    )
    if expect_error:
        assert result["isError"] is True
        return result
    assert result["isError"] is False, result
    return _OBJ.validate_python(result["structuredContent"])


async def _call_rows(
    client: httpx.AsyncClient, name: str, arguments: Mapping[str, object], key: str
) -> list[dict[str, object]]:
    return _ROWS.validate_python((await tool_call(client, name, arguments))[key])


def mcp_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="http://127.0.0.1:8280",
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {_TOKEN}"},
    )


def browser_client(bridge: HostExternalMcpBridge) -> httpx.AsyncClient:
    local_routes = LocalRoutes(
        bridge.writes,
        bridge.turns,
        bridge.provider_roster,
        OriginPrincipal(f"operator:{CLUSTER}"),
        {},
        os.geteuid(),
        {},
        {},
        aliases=bridge.aliases,
        lookup_number=bridge.resolve_alias,
        external_bridge=bridge,
    )
    route_map = local_operator_routes(local_routes, None, None)

    async def call_host(path: str, payload: dict[str, object]) -> Response:
        handler = route_map[("POST", f"/host-local/{path}")]
        status, body_bytes, ctype = await handler(json.dumps(payload).encode())
        return Response(content=body_bytes, status_code=status, media_type=ctype)

    browser_app = create_browser_app(
        call_host,
        gateway_token_digest=_TOKEN_DIGEST,
        monotonic=lambda: 100.0,
        wall_clock=lambda: 1_700_000_000.0,
        mint_session=lambda: "session-token-1",
    )
    return httpx.AsyncClient(
        base_url="http://127.0.0.1:8080", transport=httpx.ASGITransport(app=browser_app)
    )


async def ui_req(
    ui: httpx.AsyncClient,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
    *,
    expected: int = 200,
) -> dict[str, object]:
    resp = await ui.request(method, path, json=body, headers={"Authorization": f"Bearer {_TOKEN}"})
    assert resp.status_code == expected, resp.text
    return _OBJ.validate_python(resp.json())


async def _ask_single(
    client: httpx.AsyncClient, caller: str, title: str, content: str, opt: str, label: str
) -> dict[str, object]:
    return await tool_call(
        client,
        "ask",
        {
            "caller": caller,
            "questions": [
                {
                    "title": title,
                    "content": content,
                    "type": "single_select",
                    "options": [{"id": opt, "label": label}],
                }
            ],
        },
    )


async def test_bridge_claim_and_label_directory(tmp_path: Path) -> None:
    app, _bridge, registered = setup_bridge_app(tmp_path)
    async with mcp_client(app) as client:
        await _init_session(client)
        identity = await tool_call(client, "register_agent", {"label": "Local AGY"})
        uid = str(identity["uuid"])
        assert identity == {"uuid": uid, "alias": 1, "label": "Local AGY"}

        spawned = await tool_call(
            client,
            "spawn_agent",
            {
                "caller": uid,
                "model": "gemini-4-hydrogen",
                "prompt": "Bootstrap",
                "operation_key": "bridge-spawn-1",
            },
        )
        assert spawned["harness"] == "antigravity"
        assert len(registered) == 1 and registered[0].harness is Harness.ANTIGRAVITY
        facts = registered[0].managed_birth
        assert facts is not None and (facts.parent, facts.spawner) == (None, UUID(uid))

        await _init_session(client)
        duet = {"caller": uid}
        _ = await tool_call(client, "set_label", {**duet, "label": "Pair Copilot"})
        asked = await _ask_single(client, uid, "Mode", "Pick mode?", "fast", "Fast")
        qids = _INTS.validate_python(asked["question_ids"])
        assert len(qids) == 1
        assert len(await _call_rows(client, "list_open_questions", duet, "questions")) == 1
        closed = await tool_call(client, "close_question", {**duet, "question_id": qids[0]})
        assert closed["closed"] is True
        assert await _call_rows(client, "list_open_questions", duet, "questions") == []
        page = await tool_call(client, "list_agents", {"query": "copilot", "limit": 10})
        assert page["total"] == 1 and len(_ROWS.validate_python(page["agents"])) == 1
        machines = await _call_rows(client, "list_machines", {}, "machines")
        assert any(m["name"] == "mini" for m in machines)


async def test_bridge_bidirectional_messaging_and_cluster_status(tmp_path: Path) -> None:
    app, bridge, _reg = setup_bridge_app(tmp_path)
    async with mcp_client(app) as client:
        await _init_session(client)
        identity = await tool_call(client, "register_agent", {"label": "Local AGY"})
        alias = int(str(identity["alias"]))
        assert (
            bridge.deliver_to_external(
                UUID(str(identity["uuid"])),
                OriginPrincipal(f"agent:{AGENT}"),
                "Check mini logs",
                OperationKey("i2e-1"),
            )
            is not None
        )
        caller = {"caller": identity["uuid"]}
        msgs = await _call_rows(client, "get_inbox", caller, "messages")
        assert len(msgs) == 1 and msgs[0]["content"] == (
            f"<system_note>\nPeer message from agent #405 ({AGENT}):\n\n"
            "Check mini logs\n</system_note>"
        )
        inbox_id = msgs[0]["id"]
        assert isinstance(inbox_id, int)
        acked = await tool_call(client, "ack_inbox", {**caller, "inbox_ids": [inbox_id]})
        assert acked["acked"] == 1
        reply_args = {**caller, "content": "Checked cleanly", "inbox_id": inbox_id}
        _ = await tool_call(client, "display_to_user", reply_args)
        assert bridge.read_external_last_message(alias) == (True, "Checked cleanly")

        sent = await tool_call(
            client, "send_message", {**caller, "to": "405", "content": "Hello #405"}
        )
        with read_transaction(
            bridge.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert object_of(
                conn.execute(
                    "SELECT content FROM host_inbox WHERE id = ?", (sent["inbox_id"],)
                ).fetchone
            ) == ("Hello #405",)

        ext = await tool_call(client, "get_status", {"agent": str(alias)})
        native = await tool_call(client, "get_status", {"agent": 405})
        assert set(ext) == set(native) == {"uuid", "alias", "label", "status"}
        assert ext["alias"] == alias and native["uuid"] == str(AGENT)
        directory = await bridge.read_agent_directory()
        wire = await tool_call(client, "list_agents", {})
        assert wire["agents"] == [row.model_dump(mode="json") for row in directory.agents]
        interrupted = await tool_call(
            client, "interrupt_agent", {"agent": str(alias), "message": "Pause this turn"}
        )
        assert interrupted["interrupted"] is False and interrupted["inbox_id"] is not None
        assert (await tool_call(client, "get_last_message", {"agent": "405"}))["text"] is None
        assert (await tool_call(client, "interrupt_agent", {"agent": 405}))["interrupted"] is False
        listed = await _call_rows(client, "list_agents", {}, "agents")
        assert any(row.get("alias") == alias for row in listed)


async def test_bridge_schedules_reach_a_local_agent_through_the_engine(tmp_path: Path) -> None:
    app, bridge, _reg = setup_bridge_app(tmp_path)

    async with mcp_client(app) as client:
        await _init_session(client)
        bad = {"name": "bad", "trigger_kind": "every", "interval_seconds": 60}
        bad |= {"script": "print(1)", "target_agent": 405}
        _ = await tool_call(client, "create_schedule", bad, expect_error=True)
        sched = await tool_call(
            client,
            "create_schedule",
            {
                "name": "Ping",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "message": "Tick",
                "target_agent": "405",
            },
        )
        sid = sched["id"]
        assert isinstance(sid, int)
        assert sched["source"] == "machine"
        assert str(sched["creator_agent_uuid"] or "") == ""
        assert (await tool_call(client, "get_schedule", {"schedule_id": sid}))["name"] == "Ping"
        assert len(await _call_rows(client, "list_schedules", {}, "schedules")) == 1
        run_now = await tool_call(
            client, "manage_schedule", {"schedule_id": sid, "action": "run_now"}
        )
        assert run_now["action"] == "run_now"
        sink = bridge.schedule_engine.sink
        assert isinstance(sink, RecordedSink)
        assert [(sent[0], sent[1], sent[3]) for sent in sink.sent] == [("node", AGENT, "Tick")]
        cancelled = await tool_call(
            client, "manage_schedule", {"schedule_id": sid, "action": "cancel"}
        )
        assert cancelled["status"] == "cancelled"
        _ = await tool_call(client, "get_schedule", {"schedule_id": sid}, expect_error=True)


async def test_bridge_memory_and_subscriptions(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    (mem_dir / "notes").mkdir(parents=True)
    _ = (mem_dir / "notes" / "alpha.md").write_text(
        "# Alpha\nCluster parity note line\n", encoding="utf-8"
    )
    app, bridge, _reg = setup_bridge_app(tmp_path, memory_root=mem_dir)

    async with mcp_client(app) as client:
        await _init_session(client)
        identity = await bridge.register_agent("Memory")
        local_hits = await _call_rows(client, "memory_search", {"query": "parity"}, "results")
        assert local_hits and local_hits[0]["path"] == "notes/alpha.md"
        read_res = await tool_call(client, "memory_read", {"path": "notes/alpha.md"})
        assert "Cluster parity" in str(read_res["content"])
        _ = await tool_call(client, "memory_read", {"path": "../secret.txt"}, expect_error=True)
        for removed in ("subscribe_events", "unsubscribe_events", "list_subscriptions"):
            _ = await tool_call(client, removed, {}, expect_error=True)
        unsub = await _mcp_rpc(
            client,
            "events/unsubscribe",
            {
                "name": "inbox.message_received",
                "arguments": {"agent_uuid": identity["uuid"]},
                "delivery": {"mode": "webhook", "url": "https://hooks.example.com/none"},
            },
        )
        assert unsub == {}


async def test_bridge_cross_host_routing(tmp_path: Path) -> None:
    _app, bridge, _reg = setup_bridge_app(tmp_path, with_peer=True)
    remote_uuid = UUID("0190a000-0000-7000-8000-000000000999")
    calls: list[tuple[str, object]] = []
    replies: dict[str, object] = {
        "ReadAgentStatus": AgentStatusRead(status="running"),
        "ReadAgentLastMessage": AgentLastMessageRead(text="Remote reply"),
    }

    async def host_deliver(**fields: object) -> dict[str, object]:
        calls.append(("host_deliver", (fields["target_node"], fields["sender_principal"])))
        return {"inbox_id": 7}

    class _FakePeerCalls:
        async def call(self, caller: UUID | None, target: UUID, request: object) -> object:
            name = type(request).__name__
            # Every call of the MCP bridge is a call of this node, never of one of its Agents.
            calls.append(("peer_call", (caller, target, name)))
            return replies.get(name, AgentInterruptResult(interrupted=True))

        async def spawn_remote_external(
            self, spawner: UUID, target_machine: str, request: object
        ) -> int:
            calls.append(("spawn", (spawner, target_machine, getattr(request, "model", None))))
            return 501

    with host_db_connection(bridge.host_db_path, darwin=False) as conn:
        _ = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(
                499,
                str(remote_uuid),
                "air",
                bridge.now_iso(),
                name="RemoteWorker",
                harness="claude_code",
                status="running",
            ),
        )
    bridge.host_deliver = cast(HostDeliverFn, host_deliver)
    bridge.agent_calls = cast(AgentPeerCalls, _FakePeerCalls())

    assert (await bridge.get_status(499))["uuid"] == str(remote_uuid)
    assert (await bridge.get_last_message(499))["text"] == "Remote reply"
    assert (await bridge.interrupt_agent(499, message="Stop remote"))["interrupted"] is True
    spawner = await bridge.register_agent("Remote Spawner")
    assert (
        await bridge.send_message(
            499, "Ping remote", from_agent_uuid=str(spawner["uuid"]), operation_key="fixture-k1"
        )
    )["inbox_id"] == 7
    work = {"machine": "air", "model": "sonnet", "prompt": "Work", "operation_key": "fixture-sp1"}
    with pytest.raises(LookupError, match="Unknown caller UUID"):
        _ = await bridge.spawn_agent(work, spawner="0190a000-0000-7000-8000-000000000998")
    assert (await bridge.spawn_agent(work, spawner=str(spawner["uuid"])))["machine"] == "air"
    assert calls == [
        ("peer_call", (None, remote_uuid, "ReadAgentStatus")),
        ("peer_call", (None, remote_uuid, "ReadAgentLastMessage")),
        ("peer_call", (None, remote_uuid, "InterruptAgent")),
        ("host_deliver", ("air", f"external:{spawner['uuid']}")),
        ("spawn", (UUID(str(spawner["uuid"])), "air", "sonnet")),
    ]


async def _assert_ui_roster_and_inbox(ui: httpx.AsyncClient, ext_uuid: str, ext_alias: int) -> str:
    live = await ui_req(ui, "GET", "/api/chat/live/agents")
    roster = AgentRoster.model_validate_json(json.dumps(live))
    row = next(r for r in roster.agents if str(r.agent) == ext_uuid)
    assert (row.harness, row.status) == ("external_mcp", "online")
    ext_row = next(r for r in _ROWS.validate_python(live["agents"]) if r["agent"] == ext_uuid)
    assert ext_row["alias"] == str(ext_alias) and "unread_count" not in ext_row
    cv_init = _OBJ.validate_python(ext_row["chat_view"])
    assert (cv_init["hidden"], cv_init["unread"], cv_init["seen_id"]) == (False, True, "0")
    caps = _OBJ.validate_python(ext_row["capabilities"])
    assert "mark_displays_read" not in caps and caps["advance_chat_seen"] is True
    assert "activity" not in caps
    tl = await ui_req(ui, "GET", f"/api/agents/{ext_uuid}/timeline?order=desc&limit=32")
    tl_entries = _ROWS.validate_python(tl["entries"])
    pub_id = tl_entries[0]["publication_id_decimal"]
    assert tl_entries[0]["entry_kind"] == "display_to_user" and "unread" not in tl_entries[0]
    assert isinstance(pub_id, str) and int(pub_id) >= 1
    inbox_res = await ui_req(
        ui,
        "POST",
        f"/api/agents/{ext_uuid}/inbox",
        {"operation_key": "ui-send-1", "content": "Hi duet"},
    )
    assert inbox_res["inserted"] is True
    return pub_id


async def _assert_ui_questions_and_displays(
    ui: httpx.AsyncClient, ext_uuid: str, pub_id: str
) -> None:
    qs = await ui_req(ui, "GET", f"/api/agents/{ext_uuid}/questions")
    qid = _ROWS.validate_python(qs["open"])[0]["id"]
    assert isinstance(qid, int)
    ans_path = f"/api/agents/{ext_uuid}/questions/answers"
    for status_code, op_key, target_id in ((200, "ans-1", qid), (409, "ans-2", 999999)):
        res = await ui_req(
            ui,
            "POST",
            ans_path,
            {
                "operation_key": op_key,
                "answers": {
                    "expected_ids": [target_id],
                    "results": [{"id": target_id, "answer": {"option_ids": ["prod"]}}],
                },
            },
            expected=status_code,
        )
        if status_code == 409:
            assert res["code"] == "questions_changed"
    tl2 = await ui_req(ui, "GET", f"/api/agents/{ext_uuid}/timeline?order=desc&limit=32")
    ids = _INTS.validate_python([e["inbox_id"] for e in _ROWS.validate_python(tl2["entries"])])
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == len(ids)
    seen = await ui_req(
        ui,
        "POST",
        f"/api/agents/{ext_uuid}/view",
        {"action": "advance_chat_seen", "operation_key": "vs1", "up_to_id": pub_id},
    )
    cv = _OBJ.validate_python(seen["chat_view"])
    assert (cv["hidden"], cv["unread"], cv["seen_id"]) == (False, False, pub_id)
    legacy = await ui.post(f"/api/agents/{ext_uuid}/displays/read", json={})
    assert legacy.status_code in {404, 405}
    assert await ui_req(ui, "GET", f"/api/agents/{ext_uuid}/steps") == {
        "steps": [],
        "updated_at": None,
        "max_visible_items": 6,
    }


async def test_bridge_node_http_routes(tmp_path: Path) -> None:
    app, bridge, _reg = setup_bridge_app(tmp_path)
    async with mcp_client(app) as client:
        await _init_session(client)
        claimed = await tool_call(
            client,
            "register_agent",
            {"label": "Duet"},
        )
        ext_uuid, ext_alias = str(claimed["uuid"]), int(str(claimed["alias"]))
        display = {"caller": ext_uuid, "content": "Hello UI", "suggestions": ["Ship"]}
        _ = await tool_call(client, "display_to_user", display)
        _ = await _ask_single(client, ext_uuid, "Env", "Target?", "prod", "Prod")
        _ = await tool_call(
            client,
            "set_label",
            {"label": "Unbound"},
            headers={"Authorization": f"Bearer {_TOKEN}", "Mcp-Session-Id": "unbound-sess"},
            expect_error=True,
        )
    async with browser_client(bridge) as ui:
        pub_id = await _assert_ui_roster_and_inbox(ui, ext_uuid, ext_alias)
        # the agent's number works where its UUID does
        assert (await ui_req(ui, "GET", f"/api/agents/{ext_alias}/questions"))["open"]
        await _assert_ui_questions_and_displays(ui, ext_uuid, pub_id)


async def test_issuer_url_config_and_router_wiring(tmp_path: Path) -> None:
    _, _, cfg, _ = _build_config(tmp_path / "cfg")
    over = apply_external_runtime_overrides(
        cfg,
        issuer_url="https://mini.example.ts.net/",
        allow_fake_ip_webhooks=True,
        environ={"MEIVA_MEMORY_SEARCH_URI": "http://127.0.0.1:8290/"},
    )
    assert (
        over.external_mcp_issuer_url,
        over.external_mcp_allow_fake_ip_webhooks,
        over.memory_search_uri,
    ) == (
        "https://mini.example.ts.net",
        True,
        "http://127.0.0.1:8290",
    )
    sub_tmp = tmp_path / "b"
    _app, bridge, _reg = setup_bridge_app(sub_tmp)
    b2, router = build_external_mcp_router(
        state_dir=sub_tmp / "host" / "state",
        local_node="mini",
        darwin=False,
        gateway_token_digest=_TOKEN_DIGEST,
        clock=bridge.clock,
        allocate_uuid=bridge.allocate_uuid,
        mint_secret=lambda: "fixture-router-secret-000000000000001",
        writes=bridge.writes,
        provider_roster=bridge.provider_roster,
        aliases=bridge.aliases,
        turns=bridge.turns,
        schedule_engine=bridge.schedule_engine,
        default_timezone="UTC",
        issuer_url=over.external_mcp_issuer_url,
        allow_fake_ip_webhooks=over.external_mcp_allow_fake_ip_webhooks,
    )
    assert b2.hub.allow_fake_ip_webhooks is True
    oauth_app = FastAPI()
    oauth_app.include_router(router)
    async with mcp_client(oauth_app) as client:
        resp = await client.get("/.well-known/oauth-authorization-server")
        assert _OBJ.validate_python(resp.json())["issuer"] == "https://mini.example.ts.net"
