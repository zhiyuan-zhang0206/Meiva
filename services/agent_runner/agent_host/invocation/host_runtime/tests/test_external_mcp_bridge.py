from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
from fastapi import FastAPI
from pydantic import TypeAdapter

from base.agents.inbox.host_write import OriginPrincipal, machine_schedule_principal
from base.api_contracts.agent_contract import Harness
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
    ensure_host_db,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
    build_external_mcp_router,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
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


async def test_bridge_memory_and_retired_subscription_tools(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    (mem_dir / "notes").mkdir(parents=True)
    _ = (mem_dir / "notes" / "alpha.md").write_text(
        "# Alpha\nCluster parity note line\n", encoding="utf-8"
    )
    app, _bridge, _reg = setup_bridge_app(tmp_path, memory_root=mem_dir)

    async with mcp_client(app) as client:
        await _init_session(client)
        local_hits = await _call_rows(client, "memory_search", {"query": "parity"}, "results")
        assert local_hits and local_hits[0]["path"] == "notes/alpha.md"
        read_res = await tool_call(client, "memory_read", {"path": "notes/alpha.md"})
        assert "Cluster parity" in str(read_res["content"])
        _ = await tool_call(client, "memory_read", {"path": "../secret.txt"}, expect_error=True)
        for removed in ("subscribe_events", "unsubscribe_events", "list_subscriptions"):
            _ = await tool_call(client, removed, {}, expect_error=True)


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
