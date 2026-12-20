from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import jsonschema
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from pydantic import TypeAdapter

from base.agents.inbox.host_write import OriginPrincipal, machine_schedule_principal
from base.agents.to_user.delivery.sqlite_store import (
    append_inline_publication,
    ensure_publication_schema,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import AttachedRunStatus
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.web.routes import BROWSER_ROUTES, WEB_PROXY, WEB_PROXY_METHODS
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.peer_contract.trust import AgentNumbering
from base.cluster.authority.tests.hosting_fixture import record_hosts, record_local
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
    apply_external_runtime_overrides,
)
from services.agent_runner.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.bindings import (
    mcp_tools,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedSink,
    recorded_schedule_engine,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    PeerConfig,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    AgentSummaryInput,
    ensure_host_db,
    upsert_local_agent_summary,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
    build_external_mcp_router,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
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
from services.agent_runner.browser_http.server import (
    build_browser_listener,
    build_browser_listener_app,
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


async def _unavailable_status(_cascade: str) -> AttachedRunStatus:
    return "unavailable"


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _build_config(base: Path, *, with_peer: bool = False) -> tuple[Path, Path, HostConfig]:
    home, user_home, ws_root, parent_ws = (
        base / "host",
        base / "user",
        base / "child",
        base / "parent",
    )
    for d in (home, user_home / ".claude", user_home / ".codex", ws_root, parent_ws):
        d.mkdir(parents=True, mode=0o700)
    peer = (
        PeerConfig(
            port=18282,
            cluster_token_file=home / "cluster-token",
            endpoints={"air": "http://127.0.0.1:18282"},
        )
        if with_peer
        else None
    )
    cfg = HostConfig(
        node="mini",
        cluster=CLUSTER,
        agent_numbering=AgentNumbering("a" * 64, 100, (("mini", 0),)),
        agents=[
            AgentConfig(
                agent=AGENT,
                host_node="mini",
                workspace=parent_ws,
                activate=True,
            )
        ],
        claude=Path("/usr/bin/false").resolve(),
        codex=Path("/usr/bin/false").resolve(),
        antigravity=Path("/usr/bin/false").resolve(),
        workspace_root=ws_root,
        peer=peer,
        enable_sdk=True,
        port=18281,
        local_token_file=home / "token",
    )
    return home, user_home, cfg


def setup_bridge_app(
    tmp_path: Path,
    *,
    webhook_transport: httpx.MockTransport | None = None,
    memory_root: Path | None = None,
    with_peer: bool = False,
    extra_roster: Mapping[UUID, Harness] | None = None,
) -> tuple[FastAPI, HostExternalMcpBridge, list[AgentConfig]]:
    home, user_home, config = _build_config(tmp_path, with_peer=with_peer)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    state = prepare_managed_birth(
        config,
        registry=HostRegistry(home.resolve(), darwin=False, now=lambda: now),
        meiva_home=user_home,
    )
    assert state is not None
    agents_dir = home / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    known = {
        OriginPrincipal(f"user:{CLUSTER}"),
        OriginPrincipal(f"agent:{AGENT}"),
        machine_schedule_principal("mini"),
    }
    active: set[UUID] = set()
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            agents_dir.parent / "host.db",
            CLUSTER,
            frozenset({"mini", "air"}),
            "mini",
            False,
            2,
            Lock(),
        ),
        lambda p, a: a in active and (p in known or p.value.startswith("external:")),
        _NoWake(),
    )
    record_hosts(
        writes.node.host_db,
        "mini",
        *((entry.agent, entry.host_node) for entry in state.config.agents),
    )
    provisioned = provision(writes, state.config, home=home, user_home=user_home)
    active.update(provisioned.local_agents)
    roster: dict[UUID, Harness] = {AGENT: Harness.CLAUDE_CODE, **(extra_roster or {})}
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        _ = ensure_placement_directory(writes, entry.agent)
        writes.activate(entry.agent)
        record_local(writes.node.host_db, writes.node.local_node, entry.agent)
        roster[entry.agent] = entry.harness
        known.add(OriginPrincipal(f"agent:{entry.agent}"))
        active.add(entry.agent)
        registered.append(entry)

    uuids = iter(UUID(f"01900000-0000-7000-8000-{i:012d}") for i in range(500, 580))
    secrets_iter = iter(f"fixture-secret-{i:032d}" for i in range(1, 50))
    birth = ManagedBirthService(
        state,
        writes,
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
    turns = HostTurnExecutor(writes, default_exec, lambda: now)

    async def live_reply(
        agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        del agent, inbox_id, authorize
        return None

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
        aliases=LegacyAgentAliases({405: AGENT}, {AGENT: 405}),
        delivery=turns,
        projection=ProjectionReader(writes, live_reply=live_reply, now=lambda: now),
        attached_run_status=AttachedRunStatusReader(writes, _unavailable_status),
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
                tools=mcp_tools(bridge.capabilities),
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


_NULL_A = UUID("01900000-0000-7000-8000-000000000490")
_NULL_B = UUID("01900000-0000-7000-8000-000000000491")
_TOP = "stored-non-v7"
_TIE = "stored-tie"


def _seed_directory(bridge: HostExternalMcpBridge) -> tuple[str, ...]:
    stamp = bridge.now_iso()
    with bridge.open_db() as conn:
        _ = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(
                500, _TOP, "mini", stamp, name="Hidden Lead", meta_json='{"display_to_user":false}'
            ),
        )
        _ = upsert_local_agent_summary(
            conn, AgentSummaryInput(405, _TIE, "mini", stamp, name="", meta_json="{malformed")
        )
        _ = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(
                800,
                str(AGENT),
                "mini",
                stamp,
                name="Shadowed",
                meta_json='{"display_to_user":false}',
            ),
        )
        _ = conn.execute(
            "INSERT INTO peer_agent_summary_cache "
            "(agent_id, agent_uuid, host, name, updated_at, synced_at) VALUES (?, ?, ?, ?, ?, ?)",
            (499, _TOP, "air", "Older copy", "2026-12-14T00:00:00Z", stamp),
        )
        return tuple(conn.iterdump())


async def _directory_round_trip(client: httpx.AsyncClient) -> dict[str, object]:
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_agents"}}
    denied = await client.post("/mcp", json=rpc, headers={"Authorization": "Bearer invalid"})
    assert denied.status_code == 401
    catalog = await _mcp_rpc(client, "tools/list", {})
    tools = [
        tool for tool in _ROWS.validate_python(catalog["tools"]) if tool["name"] == "list_agents"
    ]
    assert len(tools) == 1
    tool = tools[0]
    omitted = await _mcp_rpc(client, "tools/call", {"name": "list_agents"})
    assert omitted["isError"] is False
    page = _OBJ.validate_python(omitted["structuredContent"])
    output = _OBJ.validate_python(tool["outputSchema"])
    assert "$defs" in output
    jsonschema.validate(page, output)
    assert json.loads(str(_ROWS.validate_python(omitted["content"])[0]["text"])) == page
    nullable = {"query": None, "limit": None, "before_alias": None, "display_to_user": None}
    jsonschema.validate(nullable, _OBJ.validate_python(tool["inputSchema"]))
    assert await tool_call(client, "list_agents", nullable) == page
    return page


async def test_authenticated_directory_schemas_filters_and_cursor(tmp_path: Path) -> None:
    app, bridge, _ = setup_bridge_app(
        tmp_path, extra_roster={_NULL_A: Harness.CODEX, _NULL_B: Harness.CLAUDE_CODE}
    )
    before = _seed_directory(bridge)
    async with mcp_client(app) as client:
        page = await _directory_round_trip(client)
        peer = {"uuid": str(AGENT), "alias": 405, "label": None}
        top = {"uuid": _TOP, "alias": 500, "label": "Hidden Lead"}
        tie = {"uuid": _TIE, "alias": 405, "label": ""}
        tail = [{"uuid": str(agent), "alias": None, "label": None} for agent in (_NULL_B, _NULL_A)]
        assert page == {"agents": [top, tie, peer, *tail], "total": 5, "next_cursor": None}
        for args, expected, total, cursor in (
            ({"limit": 1}, [top], 5, 500),
            ({"before_alias": 500}, [tie, peer], 2, None),
            ({"limit": 2}, [top, tie], 5, 405),
            ({"before_alias": 405}, [], 0, None),
            ({"limit": 4}, [top, tie, peer, tail[0]], 5, None),
            ({"display_to_user": True}, [tie, peer, *tail], 4, None),
            ({"display_to_user": False, "query": "  LEAD  "}, [top], 1, None),
            ({"query": " STORED-NON-V7 "}, [top], 1, None),
            ({"query": "405"}, [tie, peer], 2, None),
            ({"before_alias": MAX_SEQ + 1}, [top, tie, peer], 3, None),
        ):
            assert await tool_call(client, "list_agents", args) == {
                "agents": expected,
                "total": total,
                "next_cursor": cursor,
            }
    with bridge.open_db(read_only=True) as conn:
        assert tuple(conn.iterdump()) == before


async def test_authenticated_directory_rejects_invalid_arguments(tmp_path: Path) -> None:
    app, _bridge, _ = setup_bridge_app(tmp_path)
    async with mcp_client(app) as client:
        invalid: tuple[object, ...] = (
            None,
            [],
            "",
            1,
            False,
            {"query": 4},
            {"query": "q" * 201},
            {"display_to_user": "false"},
            {"before_alias": 0},
            {"before_alias": 2.0},
            {"limit": True},
            {"limit": 0},
            {"limit": 201},
            {"caller": str(AGENT)},
        )
        for args in invalid:
            result = await _mcp_rpc(
                client, "tools/call", {"name": "list_agents", "arguments": args}
            )
            assert set(result) == {"content", "isError"} and result["isError"] is True
            assert _ROWS.validate_python(result["content"])[0]["type"] == "text"


async def test_bridge_schedules_reach_a_local_agent_through_the_engine(tmp_path: Path) -> None:
    app, bridge, _reg = setup_bridge_app(tmp_path)

    async with mcp_client(app) as client:
        await _init_session(client)
        _ = await tool_call(client, "get_schedule", {"schedule_id": 4242}, expect_error=True)
        _ = await tool_call(
            client,
            "manage_schedule",
            {"schedule_id": 4242, "action": "disable"},
            expect_error=True,
        )
        bad = {"name": "bad", "trigger_kind": "every", "interval_seconds": 60}
        bad |= {"script": "print(1)", "target_agent": 405}
        _ = await tool_call(client, "create_schedule", bad, expect_error=True)
        mismatched = await tool_call(
            client,
            "create_schedule",
            {
                "name": "Ping",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "message": "Tick",
                "target_agent": "405",
                "caller": str(AGENT),
            },
            headers={"X-Meiva-Agent-UUID": str(OTHER_AGENT)},
            expect_error=True,
        )
        assert "disagrees" in str(mismatched["content"])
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


async def _assert_invalid_operation_arguments(client: httpx.AsyncClient, schedule_id: int) -> None:
    invalid: tuple[tuple[str, object], ...] = (
        ("list_schedules", {"extra": True}),
        ("get_schedule", {"schedule_id": 0}),
        ("get_schedule", {"schedule_id": "1"}),
        ("get_schedule", {"schedule_id": schedule_id, "extra": True}),
        ("create_schedule", {"name": "n", "trigger_kind": "every", "message": "m"}),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": 405,
                "interval_seconds": 60,
                "extra": True,
            },
        ),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "at",
                "message": "m",
                "target_agent": 405,
                "run_at": "2026-12-18T09:00:00",
            },
        ),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": True,
                "interval_seconds": 60,
            },
        ),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": 405,
                "interval_seconds": 60,
                "caller": None,
            },
        ),
        (
            "create_schedule",
            {
                "name": "n",
                "trigger_kind": "every",
                "message": "m",
                "target_agent": 405,
                "interval_seconds": 60,
                "caller": "01900000-0000-7000-8000-000000009999",
            },
        ),
        ("manage_schedule", {"schedule_id": schedule_id, "action": "pause"}),
        ("manage_schedule", {"schedule_id": 0, "action": "disable"}),
        ("memory_search", {"query": "   "}),
        ("memory_search", {"query": "q", "k": 0}),
        ("memory_search", {"query": "q", "k": 51}),
        ("memory_search", {"query": "q", "extra": True}),
        ("memory_read", {"path": "../secret.md"}),
        ("memory_read", {"path": "/etc/passwd"}),
        ("memory_read", {"path": r"alpha.md\r"}),
        ("memory_read", {"path": "alpha.md", "extra": True}),
        ("get_status", {}),
        ("get_status", {"agent": "   "}),
        ("get_status", {"agent": True}),
        ("get_status", {"agent": 405, "extra": True}),
        ("get_status", {"agent": 405, "caller": str(AGENT)}),
        ("get_last_message", {}),
        ("get_last_message", {"agent": 0}),
        ("list_machines", {"extra": True}),
        ("send_message", {}),
        ("send_message", {"caller": str(AGENT), "to": 405}),
        ("send_message", {"caller": str(AGENT), "to": 405, "content": "   "}),
        ("send_message", {"caller": str(AGENT), "to": 405, "content": "hi", "extra": True}),
        ("send_message", {"caller": "", "to": 405, "content": "hi"}),
        ("spawn_agent", {"caller": str(AGENT)}),
        ("spawn_agent", {"caller": str(AGENT), "model": "   "}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "harness": "bogus"}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "extra": True}),
        ("interrupt_agent", {}),
        ("interrupt_agent", {"agent": 405, "extra": True}),
        ("interrupt_agent", {"agent": 405, "message": 1}),
    )
    for name, arguments in invalid:
        result = await _mcp_rpc(
            client,
            "tools/call",
            {"name": name, "arguments": arguments},
        )
        assert result.get("isError") is True, (name, arguments, result)


def _checked_operation_tools(
    catalog: dict[str, object], operation_tools: tuple[str, ...]
) -> dict[str, dict[str, object]]:
    tools = {str(tool["name"]): tool for tool in _ROWS.validate_python(catalog["tools"])}
    for name in operation_tools:
        assert name in tools
        schema = _OBJ.validate_python(tools[name]["inputSchema"])
        assert schema["additionalProperties"] is False
        assert "outputSchema" in tools[name]
    for name in operation_tools:
        descriptors = [
            tool for tool in _ROWS.validate_python(catalog["tools"]) if tool["name"] == name
        ]
        assert len(descriptors) == 1
    return tools


async def test_operation_tools_advertise_strict_schemas_and_validate_outputs(
    tmp_path: Path,
) -> None:
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    _ = (mem_dir / "alpha.md").write_text("# Alpha\nCluster parity note\n", encoding="utf-8")
    app, _bridge, _reg = setup_bridge_app(tmp_path, memory_root=mem_dir)

    async with mcp_client(app) as client:
        await _init_session(client)
        catalog = await _mcp_rpc(client, "tools/list", {})
        operation_tools = (
            "get_status",
            "get_last_message",
            "list_machines",
            "send_message",
            "spawn_agent",
            "interrupt_agent",
            "list_schedules",
            "get_schedule",
            "create_schedule",
            "manage_schedule",
            "memory_search",
            "memory_read",
        )
        tools = _checked_operation_tools(catalog, operation_tools)

        created = await tool_call(
            client,
            "create_schedule",
            {
                "name": "Ping",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "message": "Tick",
                "target_agent": "405",
                "caller": str(AGENT),
            },
        )
        schedule_id = created["id"]
        assert isinstance(schedule_id, int)
        listed = await tool_call(client, "list_schedules", {})
        fetched = await tool_call(client, "get_schedule", {"schedule_id": schedule_id})
        managed = await tool_call(
            client, "manage_schedule", {"schedule_id": schedule_id, "action": "disable"}
        )
        hits = await tool_call(client, "memory_search", {"query": "parity"})
        note = await tool_call(client, "memory_read", {"path": "alpha.md"})
        with _bridge.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            ensure_publication_schema(conn)
            _ = append_inline_publication(
                conn,
                "fixture-inline",
                "inline last message",
                created_at=_bridge.clock(),
            )
        status = await tool_call(client, "get_status", {"agent": "405"})
        last = await tool_call(client, "get_last_message", {"agent": 405})
        machines = await tool_call(client, "list_machines", {})
        assert status["uuid"] == str(AGENT) and status["status"] == "idling"
        assert last["text"] == "inline last message"
        machine_rows = _ROWS.validate_python(machines["machines"])
        assert [row["name"] for row in machine_rows] == ["air", "mini"]
        for name, payload in (
            ("create_schedule", created),
            ("list_schedules", listed),
            ("get_schedule", fetched),
            ("manage_schedule", managed),
            ("memory_search", hits),
            ("memory_read", note),
            ("get_status", status),
            ("get_last_message", last),
            ("list_machines", machines),
        ):
            output_schema = _OBJ.validate_python(tools[name]["outputSchema"])
            jsonschema.validate(payload, output_schema)

        await _assert_invalid_operation_arguments(client, schedule_id)


async def test_issuer_url_config_and_router_wiring(tmp_path: Path) -> None:
    _, _, cfg = _build_config(tmp_path / "cfg")
    cfg = cfg.model_copy(update={"memory_search_uri": "http://127.0.0.1:8290"})
    over = apply_external_runtime_overrides(
        cfg,
        issuer_url="https://mini.example.ts.net/",
        allow_fake_ip_webhooks=True,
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
        delivery=bridge.delivery,
        schedule_engine=bridge.schedule_engine,
        default_timezone="UTC",
        attached_status=AttachedRunStatusReader(bridge.writes, _unavailable_status),
        projection=bridge.projection,
        issuer_url=over.external_mcp_issuer_url,
        allow_fake_ip_webhooks=over.external_mcp_allow_fake_ip_webhooks,
    )
    assert b2.hub.allow_fake_ip_webhooks is True
    browser = build_browser_listener(
        host="127.0.0.1",
        port=18080,
        token_digest=_TOKEN_DIGEST,
        mint_session=lambda: "unused",
        web_upstream_port=18081,
    )
    app = build_browser_listener_app(browser, {}, mcp_router=router, clock=system_clock())
    contexts = list(iter_route_contexts(app.routes))
    assert all(route.path is not None and route.methods for route in contexts)
    mounted = [(method, route.path) for route in contexts for method in route.methods or ()]
    assert sorted(mounted) == sorted(
        (*BROWSER_ROUTES, *((method, WEB_PROXY) for method in WEB_PROXY_METHODS))
    )
    async with app.router.lifespan_context(app), mcp_client(app) as client:
        resp = await client.get("/.well-known/oauth-authorization-server")
        assert _OBJ.validate_python(resp.json())["issuer"] == "https://mini.example.ts.net"
        assert (await tool_call(client, "list_agents", {"query": "405"}))["agents"] == [
            {"uuid": str(AGENT), "alias": 405, "label": None}
        ]
