from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter

from base.api_contracts.user_delivery import AgentStepsSnapshot
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
)
from base.cluster.authority.peer_contract.trust import body_digest
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    recorded_schedule_engine,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db import ensure_host_db
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_http import (
    ExternalWatch,
    handle_external_http_action,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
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
_TOKEN = "steps-bridge-token-0123456789abcdef"  # noqa: S105
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _setup_bridge(root: Path, now_box: list[datetime]) -> tuple[HostExternalMcpBridge, FastAPI]:
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    genesis_doc = signed_membership()
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            root / "node.db",
            MembershipLog(
                CLUSTER, public_key(KEYS["operator"]), body_digest(genesis_doc.signing_bytes())
            ),
            "mini",
            False,
            2,
            Lock(),
        ),
        lambda _p, _a: True,
        _NoWake(),
    )
    writes.append_membership(genesis_doc)

    async def no_turn(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("not expected")

    uuids = iter(UUID(f"0190a000-0000-7000-8000-{i:012d}") for i in range(9001, 9020))
    secrets = iter(f"fixture-sec-{i:028d}" for i in range(1, 20))
    hub = EventHub(clock=lambda: now_box[0], mint_secret=lambda: next(secrets))
    bridge = HostExternalMcpBridge(
        host_db_path=ensure_host_db(root / "state"),
        schedule_engine=recorded_schedule_engine(
            ensure_host_db(root / "state"), root / "state", lambda: now_box[0]
        ),
        default_timezone="UTC",
        local_node="mini",
        darwin=False,
        clock=lambda: now_box[0],
        allocate_uuid=lambda: next(uuids),
        hub=hub,
        writes=writes,
        provider_roster={},
        aliases=None,
        turns=HostTurnExecutor(writes, no_turn, lambda: now_box[0]),
        external_watch=ExternalWatch("a" * 32),
    )
    auth = McpAuthService(
        AuthConfig(_TOKEN_DIGEST, lambda: now_box[0], lambda: next(secrets)),
        bridge,
    )
    app = FastAPI()
    app.include_router(create_external_mcp_router(auth, McpService(bridge, hub=hub), hub))
    return bridge, app


async def _mcp_call(
    client: httpx.AsyncClient,
    rpc_id: int,
    name: str,
    arguments: dict[str, object],
    headers: dict[str, str],
) -> dict[str, object]:
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers=headers,
    )
    assert resp.status_code == 200
    return _OBJ.validate_python(resp.json()["result"])


async def _read_http_steps(bridge: HostExternalMcpBridge, ext_uuid: UUID) -> AgentStepsSnapshot:
    ans = await handle_external_http_action(bridge, "steps", ext_uuid, b"{}")
    assert ans is not None and ans[0] == 200
    return AgentStepsSnapshot.model_validate_json(ans[1])


async def test_external_mcp_set_steps_persists_reads_via_http_and_publishes_watch(
    tmp_path: Path,
) -> None:
    t0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    now_box = [t0]
    bridge, app = _setup_bridge(tmp_path, now_box)
    hdrs = {"Authorization": f"Bearer {_TOKEN}"}

    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        init = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=hdrs
        )
        sess_hdrs = {**hdrs, "Mcp-Session-Id": init.headers["mcp-session-id"]}
        claimed = await _mcp_call(
            client,
            2,
            "claim_identity",
            {"client_name": "duet-steps", "label": "Duet Steps", "harness": "claude_duet"},
            sess_hdrs,
        )
        assert claimed["isError"] is False
        ext_uuid = UUID(str(_OBJ.validate_python(claimed["structuredContent"])["uuid"]))
        assert await _read_http_steps(bridge, ext_uuid) == AgentStepsSnapshot(
            steps=[], updated_at=None, max_visible_items=6
        )

        page0 = await bridge.external_watch.wait(ext_uuid, 0, None)
        assert page0.reset is True
        waiter = asyncio.create_task(bridge.external_watch.wait(ext_uuid, 0, page0.cursor))
        await asyncio.sleep(0)

        res1 = await _mcp_call(
            client,
            3,
            "set_steps",
            {
                "steps": [
                    {"title": "Audit MCP", "status": "in_progress"},
                    {"title": "Wire UI", "status": "pending"},
                ]
            },
            sess_hdrs,
        )
        assert res1["isError"] is False
        page1 = await asyncio.wait_for(waiter, timeout=1.0)
        assert [ev.kind for ev in page1.events] == ["timeline_head"]

        snap1 = await _read_http_steps(bridge, ext_uuid)
        assert snap1.updated_at == t0
        assert [(s.title, s.status, s.status_changed_at) for s in snap1.steps] == [
            ("Audit MCP", "in_progress", t0),
            ("Wire UI", "pending", t0),
        ]

        await _assert_update_and_clear(
            client, bridge, ext_uuid, sess_hdrs, now_box, t0, page1.cursor
        )


async def _assert_update_and_clear(
    client: httpx.AsyncClient,
    bridge: HostExternalMcpBridge,
    ext_uuid: UUID,
    sess_hdrs: dict[str, str],
    now_box: list[datetime],
    t0: datetime,
    cursor1: str,
) -> None:
    t1 = t0 + timedelta(minutes=3)
    now_box[0] = t1
    res2 = await _mcp_call(
        client,
        4,
        "set_steps",
        {
            "steps": [
                {"title": "Audit MCP", "status": "done"},
                {"title": "Wire UI", "status": "pending"},
                {"title": "Await deploy", "status": "blocked", "blocked_reason": "Needs approval"},
            ]
        },
        sess_hdrs,
    )
    assert res2["isError"] is False
    snap2 = await _read_http_steps(bridge, ext_uuid)
    assert snap2.updated_at == t1
    assert [(s.title, s.status, s.blocked_reason, s.status_changed_at) for s in snap2.steps] == [
        ("Audit MCP", "done", None, t1),
        ("Wire UI", "pending", None, t0),
        ("Await deploy", "blocked", "Needs approval", t1),
    ]
    page2 = await bridge.external_watch.wait(ext_uuid, 0, cursor1)
    assert len(page2.events) == 1

    t2 = t1 + timedelta(minutes=1)
    now_box[0] = t2
    cleared = await _mcp_call(client, 5, "set_steps", {"steps": []}, sess_hdrs)
    assert cleared["isError"] is False
    assert await _read_http_steps(bridge, ext_uuid) == AgentStepsSnapshot(
        steps=[], updated_at=t2, max_visible_items=6
    )
    page3 = await bridge.external_watch.wait(ext_uuid, 0, page2.cursor)
    assert len(page3.events) == 1
    assert json.loads(json.dumps({"ok": True})) == {"ok": True}


async def test_antigravity_bridge_oauth_immutability_status_transitions_and_subscription_guard(
    tmp_path: Path,
) -> None:
    now_box = [datetime(2026, 12, 16, 10, 0, tzinfo=UTC)]
    bridge, _app = _setup_bridge(tmp_path, now_box)
    claimed = await bridge.claim_identity(
        "agy-oauth-client",
        "AGY OAuth",
        "antigravity",
        principal="oauth:agy-client-1",
    )
    agent_uuid = str(claimed["uuid"])
    assert claimed["harness"] == "antigravity"
    assert claimed["status"] == "online"

    refreshed = await bridge.claim_identity(
        "agy-oauth-client",
        "AGY OAuth Updated",
        "antigravity",
        principal="oauth:agy-client-1",
    )
    assert refreshed["uuid"] == agent_uuid

    with pytest.raises(ValueError, match="already bound"):
        _ = await bridge.claim_identity(
            "someone-else",
            "Hijack",
            "antigravity",
            principal="oauth:agy-client-1",
        )

    _ = await bridge.report_work_steps(
        agent_uuid,
        [
            {
                "item_id": "step-1",
                "kind": "agent_reasoning",
                "payload": "Investigating",
                "activity_pending": True,
            }
        ],
        turn_key="turn-1",
    )
    assert bridge.list_node_roster(live=True)[0]["status"] == "running"

    _ = await bridge.display_to_user(
        agent_uuid, "Finished investigating", operation_key="disp-done"
    )
    assert bridge.list_node_roster(live=True)[0]["status"] == "online"

    with pytest.raises(ValueError, match="inbox_message"), bridge.open_db() as conn:
        _ = bridge.store.create_subscription(
            conn,
            subscription_id="sub-bad",
            agent_uuid=agent_uuid,
            event_types=("agent_reply",),
            delivery_mode="webhook",
            webhook_url="https://chatgpt.com/hook",
            hmac_secret="whsec_" + ("A" * 44),
            now="2026-12-16T10:00:00Z",
        )
