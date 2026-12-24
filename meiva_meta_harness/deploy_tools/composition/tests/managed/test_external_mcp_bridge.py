from __future__ import annotations

import asyncio
import hashlib
import json
import stat
from collections.abc import Mapping
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from threading import Lock
from typing import cast
from uuid import UUID

import httpx
import jsonschema
import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from pydantic import TypeAdapter

from base.agents.prompt.note_text import workspace_files_text
from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import (
    BRIDGE_BINDINGS,
    BRIDGE_PULL,
    BridgeBindings,
    BridgePage,
)
from base.api_contracts.host.agent_roster import (
    RosterAgent,
    directory_position,
    encode_directory_cursor,
)
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
    prepare_managed_birth,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import mcp_tools
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedDirectory,
    RecordedSink,
    recorded_schedule_engine,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import ensure_host_db
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_identity import (
    BridgeIdentityStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
    build_external_mcp_router,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.tests.chrome_daemon import (
    fake_chrome_daemon,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import (
    fleet_store,
    seeded_registry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    FixtureSession,
    FixtureSessionDriver,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.browser_http.contracts.routes import (
    BROWSER_ROUTES,
    MCP,
)
from meiva_meta_harness.browser_http.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    create_external_mcp_router,
)
from meiva_meta_harness.browser_http.server import (
    build_browser_listener,
    build_browser_listener_app,
)
from meiva_meta_harness.deploy_tools.composition.host_runtime import (
    apply_external_runtime_overrides,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    alone_alias_at_birth,
)
from meiva_meta_harness.deploy_tools.composition.tests.managed.chrome_boundary import (
    assert_chrome_is_this_computer_only,
    short_chrome_home,
)
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal, host_admits
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import append_inline_publication
from meiva_meta_harness.host.net.browser_origins import Door

_OBJ = TypeAdapter(dict[str, object])
_ROWS = TypeAdapter(list[dict[str, object]])
_INTS = TypeAdapter(list[int])
_TOKEN = hashlib.sha256(b"bridge-fixture-token").hexdigest()
_LOCAL_TOKEN = hashlib.sha256(b"local-fixture-token").hexdigest()
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _build_config(base: Path) -> tuple[Path, Path, HostConfig]:
    home, user_home, ws_root, parent_ws = (
        base / "host",
        base / "user",
        base / "child",
        base / "parent",
    )
    for d in (home, user_home / ".claude", user_home / ".codex", ws_root, parent_ws):
        d.mkdir(parents=True, mode=0o700)
    cfg = HostConfig(
        node="mini",
        cluster=CLUSTER,
        agents=[AgentConfig(agent=AGENT, workspace=parent_ws, activate=True)],
        claude=Path("/usr/bin/false").resolve(),
        codex=Path("/usr/bin/false").resolve(),
        antigravity=Path("/usr/bin/false").resolve(),
        workspace_root=ws_root,
        enable_sdk=True,
        port=18281,
    )
    return home, user_home, cfg


def setup_bridge_app(
    tmp_path: Path,
    *,
    webhook_transport: httpx.MockTransport | None = None,
    memory_root: Path | None = None,
    with_peer: bool = False,
    extra_roster: Mapping[UUID, Harness] | None = None,
    workspaces: dict[UUID, Path] | None = None,
) -> tuple[FastAPI, HostExternalMcpBridge, list[AgentConfig]]:
    home, user_home, config = _build_config(tmp_path)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    state = prepare_managed_birth(
        config,
        registry=seeded_registry(home, *config.agents),
        meiva_home=user_home,
    )
    assert state is not None
    agents_dir = home / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    user = OriginPrincipal(f"user:{CLUSTER}")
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
        lambda principal, agent: agent in active and host_admits(principal, user=user),
        _NoWake(),
    )
    record_hosted(writes.node.host_db, *state.registry.agents)
    fleet = fleet_store(writes, (AGENT, 305))
    entries = state.registry.agents
    provisioned = provision(writes, state.config, state.registry, home=home, user_home=user_home)
    active.update(provisioned.local_agents)
    roster: dict[UUID, Harness] = {AGENT: Harness.CLAUDE_CODE, **(extra_roster or {})}
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        _ = ensure_placement_directory(writes, entry.agent)
        writes.activate(entry.agent)
        record_hosted(writes.node.host_db, entry.agent)
        roster[entry.agent] = entry.harness
        active.add(entry.agent)
        if workspaces is not None:
            workspaces[entry.agent] = entry.workspace
        registered.append(entry)

    uuids = iter(UUID(f"01900000-0000-7000-8000-{i:012d}") for i in range(500, 580))
    secrets_iter = iter(f"fixture-secret-{i:032d}" for i in range(1, 50))
    birth = ManagedBirthService(
        state,
        writes,
        fleet,
        alone_alias_at_birth(fleet),
        lambda: now,
        lambda: next(uuids),
        register,
        asyncio.Event(),
        active=active,
        peer_nodes=frozenset({"air"}) if with_peer else frozenset(),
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
    turns = DeliveryService(
        writes,
        system_clock(),
        FixtureSessionDriver(FixtureSession()),
        mint_selection=lambda: next(uuids).hex,
    )

    bridge = HostExternalMcpBridge(
        peer_directory=RecordedDirectory(),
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
        entries=entries,
        fleet=fleet,
        delivery=turns,
        projection=ProjectionReader(writes, now=lambda: now),
        attached_run_status=AttachedRunStatusReader(writes, lambda _: None),
        birth_service=birth,
        memory_root=memory_root,
        message_delivery=AgentMessageDelivery(writes),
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
_TOP = "0190b000-0000-7000-8000-000000000500"
_TIE = "0190b000-0000-7000-8000-000000000305"
_TOP_ACTIVE = datetime(2027, 1, 2, tzinfo=UTC)
_TIE_ACTIVE = datetime(2027, 1, 1, tzinfo=UTC)


def _cursor(agent: str | UUID, active: datetime | None = None) -> str:
    return encode_directory_cursor(directory_position(UUID(str(agent)), active))


def _seed_directory(bridge: HostExternalMcpBridge) -> tuple[str, ...]:
    directory = bridge.peer_directory
    assert isinstance(directory, RecordedDirectory)
    directory.rows = (
        RosterAgent(
            agent=UUID(_TOP),
            alias=500,
            node="air",
            label="Hidden Lead",
            harness="codex",
            display_to_user=False,
            last_active_at=_TOP_ACTIVE,
        ),
        RosterAgent(
            agent=UUID(_TIE),
            alias=305,
            node="air",
            label="",
            harness="codex",
            display_to_user=True,
            last_active_at=_TIE_ACTIVE,
        ),
    )
    with bridge.open_db(read_only=True) as conn:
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
    nullable = {"query": None, "limit": None, "cursor": None, "display_to_user": None}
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
        peer = {"uuid": str(AGENT), "alias": 305, "label": None}
        top = {"uuid": _TOP, "alias": 500, "label": "Hidden Lead"}
        tie = {"uuid": _TIE, "alias": 305, "label": ""}
        tail = [{"uuid": str(agent), "alias": None, "label": None} for agent in (_NULL_B, _NULL_A)]
        assert page == {
            "agents": [top, tie, peer, *tail],
            "total": 5,
            "next_cursor": None,
            "unavailable_hosts": [],
        }
        after_top, after_tie = _cursor(_TOP, _TOP_ACTIVE), _cursor(_TIE, _TIE_ACTIVE)
        for args, expected, total, cursor in (
            ({"limit": 1}, [top], 5, after_top),
            ({"cursor": after_top, "limit": 1}, [tie], 4, after_tie),
            ({"limit": 2}, [top, tie], 5, after_tie),
            ({"cursor": after_tie}, [peer, *tail], 3, None),
            ({"cursor": _cursor(_NULL_A)}, [], 0, None),
            ({"limit": 4}, [top, tie, peer, tail[0]], 5, _cursor(_NULL_B)),
            ({"display_to_user": True}, [tie, peer, *tail], 4, None),
            ({"display_to_user": False, "query": "  LEAD  "}, [top], 1, None),
            ({"query": f" {_TOP} "}, [top], 1, None),
            ({"query": "305"}, [tie, peer], 2, None),
        ):
            assert await tool_call(client, "list_agents", args) == {
                "agents": expected,
                "total": total,
                "next_cursor": cursor,
                "unavailable_hosts": [],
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
            {"cursor": 500},
            {"cursor": "500"},
            {"before_alias": 500},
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
        # A script runs any code as the user, so no MCP client may leave one here.
        for script in ({"message": "Tick", "target_agent": 305}, {"target_agent": 305}, {}):
            refused = bad | script | {"script": "print(1)"}
            _ = await tool_call(client, "create_schedule", refused, expect_error=True)
        assert await _call_rows(client, "list_schedules", {}, "schedules") == []
        mismatched = await tool_call(
            client,
            "create_schedule",
            {
                "name": "Ping",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "message": "Tick",
                "target_agent": "305",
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
                "target_agent": "305",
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
        # Without a configured memory-search service, search skips cleanly (no keyword fallback).
        skipped_hits = await _call_rows(client, "memory_search", {"query": "parity"}, "results")
        assert skipped_hits == []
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
                "target_agent": 305,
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
                "target_agent": 305,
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
                "target_agent": 305,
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
                "target_agent": 305,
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
        ("get_status", {"agent": 305, "extra": True}),
        ("get_status", {"agent": 305, "caller": str(AGENT)}),
        ("get_last_message", {}),
        ("get_last_message", {"agent": 0}),
        ("list_machines", {"extra": True}),
        ("send_message", {}),
        ("send_message", {"caller": str(AGENT), "to": 305}),
        ("send_message", {"caller": str(AGENT), "to": 305, "content": "hi", "extra": True}),
        ("send_message", {"caller": "", "to": 305, "content": "hi"}),
        ("spawn_agent", {"caller": str(AGENT)}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m"}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "label": None}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "label": ""}),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "label": "   "}),
        ("spawn_agent", {"caller": str(AGENT), "model": "   ", "label": "worker"}),
        (
            "spawn_agent",
            {"caller": str(AGENT), "model": "m", "label": "worker", "harness": "bogus"},
        ),
        ("spawn_agent", {"caller": str(AGENT), "model": "m", "label": "worker", "extra": True}),
        ("interrupt_agent", {}),
        ("interrupt_agent", {"agent": 305, "extra": True}),
        ("interrupt_agent", {"agent": 305, "message": 1}),
    )
    for name, arguments in invalid:
        result = await _mcp_rpc(
            client,
            "tools/call",
            {"name": name, "arguments": arguments},
        )
        assert result.get("isError") is True, (name, arguments, result)
    empty = {"caller": str(AGENT), "to": 305, "content": "   "}
    refused = await tool_call(client, "send_message", empty, expect_error=True)
    assert "needs text or an attached file" in str(refused["content"])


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
                "target_agent": "305",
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
            _ = append_inline_publication(
                conn,
                "fixture-inline",
                "inline last message",
                created_at=_bridge.clock(),
            )
        status = await tool_call(client, "get_status", {"agent": "305"})
        last = await tool_call(client, "get_last_message", {"agent": 305})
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


async def test_issuer_url_config_and_router_wiring(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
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
    chrome_home, chrome_socket = short_chrome_home(request)
    workspaces: dict[UUID, Path] = {}
    _app, bridge, registered = setup_bridge_app(sub_tmp, workspaces=workspaces)
    sequence = count()
    identity = BridgeIdentityStore(
        bridge.host_db_path,
        False,
        lambda: f"fixture-router-secret-{next(sequence):032d}",
        bridge.writes.node.commit_gate,
        lambda: _LOCAL_TOKEN,
    )
    b2, router, local_router = build_external_mcp_router(
        local_node="mini",
        darwin=False,
        gateway_token_digest=_TOKEN_DIGEST,
        clock=bridge.clock,
        allocate_uuid=bridge.allocate_uuid,
        mint_secret=lambda: "fixture-router-secret-000000000000001",
        writes=bridge.writes,
        provider_roster=bridge.provider_roster,
        entries=bridge.entries,
        fleet=bridge.fleet,
        delivery=bridge.delivery,
        schedule_engine=bridge.schedule_engine,
        default_timezone="UTC",
        attached_status=AttachedRunStatusReader(bridge.writes, identity.active_binding),
        bridge_identity=identity,
        projection=bridge.projection,
        issuer_url=over.external_mcp_issuer_url,
        allow_fake_ip_webhooks=over.external_mcp_allow_fake_ip_webhooks,
        workspaces=workspaces,
        birth_service=bridge.birth_service,
        message_delivery=bridge.message_delivery,
        chrome_home=chrome_home,
    )
    assert b2.hub.allow_fake_ip_webhooks is True
    browser = build_browser_listener(
        host="127.0.0.1",
        port=8280,
        token_digest=_TOKEN_DIGEST,
        mint_session=lambda: "fixture-web-session-0000000000000001",
        session_db_path=tmp_path / "sessions.sqlite3",
        # One name serving the web page and external MCP: a signed-in browser reaches `/mcp`.
        browser_origins=(_PUBLIC,),
        external_mcp_issuer_url=_PUBLIC,
    )
    app = build_browser_listener_app(
        browser, {}, mcp_router=router, local_mcp_router=local_router, clock=system_clock()
    )
    contexts = list(iter_route_contexts(app.routes))
    assert all(route.path is not None and route.methods for route in contexts)
    mounted = [(method, route.path) for route in contexts for method in route.methods or ()]
    assert sorted(mounted) == sorted(BROWSER_ROUTES)

    declared = cast("dict[int, frozenset[Door]]", app.state.opened)

    def opened(door: Door) -> set[tuple[str, str]]:
        return {
            (method, route.path or "")
            for route in iter_route_contexts(
                [r for r in app.router.routes if door in declared.get(id(r), ())]
            )
            for method in route.methods or ()
        }

    # What each door but this computer's opens. Everything else is local only.
    assert opened(Door.PUBLIC_WEB) == {r for r in BROWSER_ROUTES if r[1].startswith("/api/")}
    assert opened(Door.CLOUD_MCP) == {
        r for r in BROWSER_ROUTES if r[1] == MCP or r[1].startswith(("/oauth/", "/.well-known/"))
    }
    async with app.router.lifespan_context(app), mcp_client(app) as client:
        resp = await client.get("/.well-known/oauth-authorization-server")
        assert _OBJ.validate_python(resp.json())["issuer"] == "https://mini.example.ts.net"
        assert (await tool_call(client, "list_agents", {"query": "305"}))["agents"] == [
            {"uuid": str(AGENT), "alias": 305, "label": None}
        ]
        async with fake_chrome_daemon(chrome_socket):
            await assert_chrome_is_this_computer_only(
                app,
                client,
                public_origin=_PUBLIC,
                bearer={"Authorization": f"Bearer {_TOKEN}"},
                local_bearer=_LOCAL_AUTH,
                caller=AGENT,
            )

    async with app.router.lifespan_context(app), mcp_client(app) as client:
        await _exercise_local_sessions(client, bridge, registered)
    assert all(stat.S_IMODE(entry.workspace.stat().st_mode) == 0o700 for entry in registered)


_LOCAL_AUTH = {"Authorization": f"Bearer {_LOCAL_TOKEN}"}
_PUBLIC = "https://mini.example.ts.net"
_SESSIONS = ("00000000-0000-4000-b000-00000000f020", "00000000-0000-4000-a000-00000000f027")


async def _local_tool(
    client: httpx.AsyncClient, name: str, arguments: dict[str, object]
) -> dict[str, object]:
    response = await client.post(
        "/mcp/local",
        headers=_LOCAL_AUTH,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text
    return _OBJ.validate_python(_OBJ.validate_python(response.json())["result"])


async def _local_ok(
    client: httpx.AsyncClient, name: str, arguments: dict[str, object]
) -> dict[str, object]:
    result = await _local_tool(client, name, arguments)
    assert result["isError"] is False, (name, result)
    return _OBJ.validate_python(result["structuredContent"])


def _claim(provider: str, session: str, label: str) -> dict[str, object]:
    return {"provider": provider, "native_session_id": session, "label": label}


async def _claim_two_sessions(
    client: httpx.AsyncClient, registered: list[AgentConfig]
) -> tuple[dict[str, object], dict[str, object]]:
    claude = _claim("claude_code", _SESSIONS[0], "  Reviewer  ")
    for bad in (
        {**claude, "label": "bad\nlabel"},
        {**claude, "native_session_id": "current"},
        {**claude, "agent_uuid": str(AGENT)},
    ):
        assert (await _local_tool(client, "claim_identity", bad))["isError"] is True, bad
    refused = await _local_tool(client, "display_to_user", {"caller": str(AGENT), "content": "x"})
    assert refused["isError"] is True and "claim_identity" in str(refused["content"])
    assert registered == []

    first, repeated = await asyncio.gather(
        *(_local_ok(client, "claim_identity", claude) for _ in range(2))
    )
    assert first == repeated
    (entry,) = registered
    assert (first["agent_uuid"], first["workspace"]) == (str(entry.agent), str(entry.workspace))
    assert (entry.harness, entry.label) == (Harness.CLAUDE_CODE, "Reviewer")
    second = await _local_ok(
        client, "claim_identity", _claim("antigravity", _SESSIONS[1], "Builder")
    )
    assert second["agent_uuid"] != first["agent_uuid"]
    return first, second


async def _exchange_one_message(
    client: httpx.AsyncClient,
    bridge: HostExternalMcpBridge,
    first: dict[str, object],
    second: dict[str, object],
) -> dict[str, object]:
    """The second session writes to the first, which reads and acknowledges it itself."""
    me, other = str(first["agent_uuid"]), str(second["agent_uuid"])
    _ = await _local_ok(
        client,
        "send_message",
        {"caller": other, "to": first["agent_alias"], "content": "Hello, Reviewer"},
    )
    pulled = await _local_ok(client, "get_inbox", {"caller": me})
    (message,) = _ROWS.validate_python(pulled["messages"])
    assert "Hello, Reviewer" in str(message["content"])

    feed = BridgeBindings.model_validate_json(
        (await client.get(BRIDGE_BINDINGS, headers=_LOCAL_AUTH)).content
    ).bindings
    assert {str(row.agent_uuid): row.native_session_id for row in feed} == {
        me: _SESSIONS[0],
        other: _SESSIONS[1],
    }
    scope = next(row for row in feed if str(row.agent_uuid) == me).model_dump(mode="json")

    async def pending() -> int:
        reply = await client.post(BRIDGE_PULL, headers=_LOCAL_AUTH, json=scope)
        return len(BridgePage.model_validate_json(reply.raise_for_status().content).items)

    assert await pending() == 1
    _ = await _local_ok(client, "ack_inbox", {"caller": me, "inbox_ids": [message["id"]]})
    assert await pending() == 0
    assert (await _local_ok(client, "get_inbox", {"caller": me}))["messages"] == []
    return scope


async def _exercise_local_sessions(
    client: httpx.AsyncClient, bridge: HostExternalMcpBridge, registered: list[AgentConfig]
) -> None:
    """Two sessions join with one machine token, talk to each other, and one is revoked."""
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    # The gateway bearer the client carries by default is not a local session's token.
    assert (await client.post("/mcp/local", json=listing)).status_code == 401
    ask = {**listing, "method": "initialize"}
    hello = await client.post("/mcp/local", headers=_LOCAL_AUTH, json=ask)
    told = str(_OBJ.validate_python(hello.json()["result"])["instructions"])
    # Claude Code cuts longer instructions.
    assert workspace_files_text(soft_limit_words=1500) in told and len(told) <= 2048
    first, second = await _claim_two_sessions(client, registered)
    writes = bridge.writes
    scope = await _exchange_one_message(client, bridge, first, second)
    show = {"caller": first["agent_uuid"], "content": "Visible reply"}
    _ = await _local_ok(client, "display_to_user", show)

    revoked = await client.post("/bridge/admin/revoke", json={"binding_id": scope["binding_id"]})
    assert revoked.status_code == 204, revoked.text
    assert (await client.post(BRIDGE_PULL, headers=_LOCAL_AUTH, json=scope)).status_code == 403
    assert (await _local_tool(client, "display_to_user", show))["isError"] is True
    _ = await _local_ok(
        client, "display_to_user", {"caller": second["agent_uuid"], "content": "Still here"}
    )
    with writes.local_turn_transaction(registered[0].agent, write=False) as (_, hosted):
        assert hosted.runner is Runner.BRIDGE
