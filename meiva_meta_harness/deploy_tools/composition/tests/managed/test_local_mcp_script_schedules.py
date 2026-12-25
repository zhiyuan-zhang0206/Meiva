"""`/mcp/local` accepts Python script schedules while public `/mcp` keeps rejecting them."""

from __future__ import annotations

import hashlib
from itertools import count
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_identity import (
    BridgeIdentityStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    build_external_mcp_router,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.browser_http.server import (
    build_browser_listener,
    build_browser_listener_app,
)

from .test_external_mcp_bridge import (
    mcp_client,
    setup_bridge_app,
    tool_call,
)

_OBJ = TypeAdapter(dict[str, object])
_TOKEN = hashlib.sha256(b"bridge-fixture-token").hexdigest()
_LOCAL_TOKEN = hashlib.sha256(b"local-fixture-token").hexdigest()
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()
_LOCAL_AUTH = {"Authorization": f"Bearer {_LOCAL_TOKEN}"}
_PUBLIC = "https://mini.example.ts.net"


async def _init_session(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "fixture", "version": "1.0"},
            },
        },
    )
    assert response.status_code == 200, response.text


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


async def test_local_mcp_accepts_scripts_while_public_mcp_rejects_them(
    tmp_path: Path,
) -> None:
    workspaces: dict[UUID, Path] = {}
    _app, bridge, _registered = setup_bridge_app(tmp_path / "b", workspaces=workspaces)
    sequence = count()
    identity = BridgeIdentityStore(
        bridge.host_db_path,
        False,
        lambda: f"fixture-script-secret-{next(sequence):032d}",
        bridge.writes.node.commit_gate,
        lambda: _LOCAL_TOKEN,
    )
    _bridge2, router, local_router = build_external_mcp_router(
        local_node="mini",
        darwin=False,
        gateway_token_digest=_TOKEN_DIGEST,
        clock=bridge.clock,
        allocate_uuid=bridge.allocate_uuid,
        mint_secret=lambda: "fixture-script-secret-000000000000001",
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
        issuer_url=_PUBLIC,
        allow_fake_ip_webhooks=True,
        workspaces=workspaces,
        birth_service=bridge.birth_service,
        message_delivery=bridge.message_delivery,
    )
    browser = build_browser_listener(
        host="127.0.0.1",
        port=8280,
        token_digest=_TOKEN_DIGEST,
        mint_session=lambda: "fixture-web-session-0000000000000001",
        session_db_path=tmp_path / "sessions.sqlite3",
        browser_origins=(_PUBLIC,),
        external_mcp_issuer_url=_PUBLIC,
    )
    app = build_browser_listener_app(
        browser, {}, mcp_router=router, local_mcp_router=local_router, clock=system_clock()
    )
    async with app.router.lifespan_context(app), mcp_client(app) as client:
        await _init_session(client)
        _ = await tool_call(
            client,
            "create_schedule",
            {
                "name": "public-script-refused",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "script": "pass",
            },
            expect_error=True,
        )
        # Without a claimed caller, /mcp/local can still create a machine script schedule.
        created = await _local_ok(
            client,
            "create_schedule",
            {
                "name": "local-script-check",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "script": (
                    "from meiva.schedules import ScheduleRunResult\n"
                    "def run():\n"
                    "    return ScheduleRunResult.noop(note='ok')\n"
                ),
            },
        )
        assert created["source"] == "machine"
        assert isinstance(created["id"], int)
        # Both script and message remain rejected on /mcp/local.
        refused = await _local_tool(
            client,
            "create_schedule",
            {
                "name": "bad-both",
                "trigger_kind": "every",
                "interval_seconds": 60,
                "script": "pass",
                "message": "hi",
            },
        )
        assert refused["isError"] is True
        # Missing machine token is rejected before dispatch.
        unauth = await client.post(
            "/mcp/local",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert unauth.status_code == 401
        listed = await client.post(
            "/mcp/local",
            headers=_LOCAL_AUTH,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert listed.status_code == 200
        tools = _OBJ.validate_python(_OBJ.validate_python(listed.json())["result"])["tools"]
        assert isinstance(tools, list)
