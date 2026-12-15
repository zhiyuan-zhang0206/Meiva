from __future__ import annotations

import asyncio
import hashlib
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
from fastapi import FastAPI
from pydantic import TypeAdapter

from base.agents.inbox.owner_write import OriginPrincipal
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
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.birth import (
    ManagedBirthService,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    AgentConfig,
    NodeConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db import ensure_host_db
from services.agent_runner.agent_host.invocation.owner_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from services.agent_runner.agent_host.invocation.owner_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnResult,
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
_ROWS = TypeAdapter(list[dict[str, object]])
_TOKEN = hashlib.sha256(b"bridge-fixture-token").hexdigest()
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _resolve_public_host(_host: str) -> tuple[str, ...]:
    return ("93.184.216.34",)


def _build_config(home: Path, user_home: Path, tmp_path: Path) -> tuple[NodeConfig, str]:
    (user_home / ".claude").mkdir()
    (user_home / ".codex").mkdir()
    ws_root = tmp_path / "child-workspaces"
    ws_root.mkdir(mode=0o700)
    parent_ws = tmp_path / "parent-workspace"
    parent_ws.mkdir(mode=0o700)
    key_file = home / "node-key"
    _ = key_file.write_text(KEYS["mini"].private_bytes_raw().hex())
    key_file.chmod(0o600)
    unsigned = replace(
        signed_membership(), agent_numbering=AgentNumbering("a" * 64, 100, (("mini", 0),))
    )
    membership = unsigned.signing_bytes()
    genesis = body_digest(membership)
    origin = signed_origin("mini")
    executable = Path("/usr/bin/false").resolve()
    parent_entry = AgentConfig(
        agent=AGENT,
        workspace=parent_ws,
        activate=True,
        placement=[
            SignedDocument(
                payload=origin.signing_bytes().decode(), signature=origin.signature.hex()
            )
        ],
    )
    return (
        NodeConfig(
            node="mini",
            cluster=CLUSTER,
            operator_key=public_key(KEYS[OPERATOR]).hex(),
            genesis_digest=genesis,
            membership=[
                SignedDocument(
                    payload=membership.decode(), signature=KEYS[OPERATOR].sign(membership).hex()
                )
            ],
            agents=[parent_entry],
            claude=executable,
            codex=executable,
            antigravity=executable,
            workspace_root=ws_root,
            node_key_file=key_file,
            enable_sdk=True,
            port=18281,
            local_token_file=home / "token",
        ),
        genesis,
    )


def _setup_bridge_app(
    tmp_path: Path,
    *,
    webhook_transport: httpx.MockTransport | None = None,
) -> tuple[FastAPI, HostExternalMcpBridge, list[AgentConfig]]:
    home, user_home = tmp_path / "host", tmp_path / "user"
    home.mkdir()
    user_home.mkdir()
    config, genesis = _build_config(home, user_home, tmp_path)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    state = prepare_managed_birth(config, home=home, uid=os.geteuid(), user_home=user_home)
    assert state is not None
    agents_dir = home / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    known = {OriginPrincipal(f"operator:{CLUSTER}"), OriginPrincipal(f"agent:{AGENT}")}
    active: set[UUID] = set()
    writes = OwnerLocalWrites(
        OwnerLocalNode(
            agents_dir,
            agents_dir.parent / "node.db",
            MembershipLog(CLUSTER, public_key(KEYS[OPERATOR]), genesis),
            "mini",
            False,
            2,
            Lock(),
        ),
        lambda principal, agent: (
            agent in active and (principal in known or principal.value.startswith("external:"))
        ),
        _NoWake(),
    )
    provisioned = provision(writes, state.config, home=home, user_home=user_home)
    active.update(provisioned.local_agents)
    roster: dict[UUID, Harness] = {AGENT: Harness.CLAUDE_CODE}
    registered: list[AgentConfig] = []

    async def register(entry: AgentConfig) -> None:
        _ = ensure_placement_directory(writes, entry.agent)
        writes.activate(entry.agent, entry.chain())
        roster[entry.agent] = entry.harness
        known.add(OriginPrincipal(f"agent:{entry.agent}"))
        active.add(entry.agent)
        registered.append(entry)

    uuids = iter(UUID(f"0190a000-0000-7000-8000-{i:012d}") for i in range(500, 560))
    secrets_iter = iter(f"secret-{i:032d}" for i in range(1, 50))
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

    async def default_exec(turn: OwnerTurnInput) -> OwnerTurnResult:
        return OwnerTurnResult(
            harness="claude_code",
            session_id="s1",
            provider_turn_id=turn.inbound.content,
            evidence_ref="ev",
            reply_ref="rep",
        )

    turns = OwnerTurnExecutor(writes, default_exec, lambda: now)
    host_db_path = ensure_host_db(home / "state")
    http_client = (
        None
        if webhook_transport is None
        else httpx.AsyncClient(transport=webhook_transport, timeout=5.0)
    )
    hub = EventHub(clock=lambda: now, http_client=http_client, allow_loopback_webhooks=True)
    bridge = HostExternalMcpBridge(
        host_db_path=host_db_path,
        local_node="mini",
        darwin=False,
        clock=lambda: now,
        allocate_uuid=lambda: next(uuids),
        hub=hub,
        writes=writes,
        provider_roster=roster,
        aliases=LegacyAgentAliases("a" * 64, {405: AGENT}, {AGENT: 405}),
        turns=turns,
        birth_service=birth,
    )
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
            McpService(bridge, allow_loopback_webhooks=True, resolve_host=_resolve_public_host),
            hub,
        )
    )
    return app, bridge, registered


async def _tool_call(
    client: httpx.AsyncClient, name: str, arguments: dict[str, object]
) -> dict[str, object]:
    headers = {"Authorization": f"Bearer {_TOKEN}"}
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    result = _OBJ.validate_python(_OBJ.validate_python(resp.json())["result"])
    assert result["isError"] is False
    return _OBJ.validate_python(result["structuredContent"])


async def test_bridge_claim_identity_and_spawn_gemini_hydrogen(tmp_path: Path) -> None:
    app, _bridge, registered = _setup_bridge_app(tmp_path)
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:8280", transport=httpx.ASGITransport(app=app)
    ) as client:
        c1 = await _tool_call(
            client, "claim_identity", {"client_name": "antigravity-local", "harness": "antigravity"}
        )
        c2 = await _tool_call(
            client, "claim_identity", {"client_name": "antigravity-local", "harness": "antigravity"}
        )
        assert isinstance(c1["alias"], int) and c1["alias"] >= 9000
        assert c1["uuid"] == c2["uuid"] and c1["alias"] == c2["alias"]

        spawned = await _tool_call(
            client,
            "spawn_agent",
            {
                "model": "gemini-4-hydrogen",
                "prompt": "Bootstrap",
                "operation_key": "bridge-spawn-1",
            },
        )
        assert spawned["harness"] == "antigravity"
        assert len(registered) == 1 and registered[0].harness is Harness.ANTIGRAVITY


async def test_bridge_bidirectional_messaging_and_cluster_status(tmp_path: Path) -> None:
    app, bridge, _reg = _setup_bridge_app(tmp_path)
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:8280", transport=httpx.ASGITransport(app=app)
    ) as client:
        claimed = await _tool_call(
            client, "claim_identity", {"client_name": "antigravity-local", "harness": "antigravity"}
        )
        alias = claimed["alias"]
        assert isinstance(alias, int)
        assert bridge.send_from_internal(
            from_agent=AGENT,
            from_alias=405,
            target_alias=alias,
            content="Check mini logs",
            operation_key="i2e-1",
        )
        msgs = _ROWS.validate_python(
            (await _tool_call(client, "get_inbox", {"agent_alias": alias}))["messages"]
        )
        assert len(msgs) == 1 and msgs[0]["content"] == "Check mini logs"
        inbox_id = msgs[0]["id"]
        assert isinstance(inbox_id, int)
        assert (
            await _tool_call(client, "ack_inbox", {"agent_alias": alias, "inbox_ids": [inbox_id]})
        )["acked"] == 1
        _ = await _tool_call(
            client,
            "post_reply",
            {"agent_alias": alias, "content": "Checked cleanly", "inbox_id": inbox_id},
        )
        assert bridge.read_external_last_message(alias) == (True, "Checked cleanly")

        sent = await _tool_call(
            client, "send_message", {"to": 405, "content": "Hello #405", "from_alias": alias}
        )
        with read_transaction(
            bridge.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            row = object_of(
                conn.execute(
                    "SELECT content FROM owner_inbox WHERE id = ?", (sent["inbox_id"],)
                ).fetchone
            )
            assert row == ("Hello #405",)

        assert (await _tool_call(client, "get_status", {"agent": alias}))["kind"] == "external"
        assert (await _tool_call(client, "get_status", {"agent": 405}))["kind"] == "cluster"
        assert (await _tool_call(client, "get_last_message", {"agent": 405}))["text"] is None
        assert (await _tool_call(client, "interrupt_agent", {"agent": 405}))["interrupted"] is False
        listed = _ROWS.validate_python((await _tool_call(client, "list_agents", {}))["agents"])
        assert any(row.get("alias") == alias for row in listed)


async def test_bridge_webhook_dispatch_through_mcp_router(tmp_path: Path) -> None:
    captured: list[tuple[dict[str, str], bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((dict(request.headers), request.content))
        return httpx.Response(202, json={"ok": True})

    app, _bridge, _reg = _setup_bridge_app(tmp_path, webhook_transport=httpx.MockTransport(handler))
    secret = hashlib.sha256(b"hook-secret").hexdigest()
    headers = {"Authorization": f"Bearer {_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        claimed = await _tool_call(
            client, "claim_identity", {"client_name": "duet", "harness": "claude_duet"}
        )
        alias = claimed["alias"]
        assert isinstance(alias, int)
        sub = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "events/subscribe",
                "params": {
                    "agent_alias": alias,
                    "event_types": ["agent_reply"],
                    "delivery_mode": "webhook",
                    "webhook_url": "https://hooks.example.com/meiva",
                    "hmac_secret": secret,
                },
            },
            headers=headers,
        )
        assert sub.status_code == 200
        _ = await _tool_call(client, "post_reply", {"agent_alias": alias, "content": "Webhook ok"})
        assert len(captured) == 1
        hdrs, body = captured[0]
        assert hdrs["x-meiva-signature"] == sign_webhook_payload(
            secret, hdrs["x-meiva-timestamp"], body
        )
