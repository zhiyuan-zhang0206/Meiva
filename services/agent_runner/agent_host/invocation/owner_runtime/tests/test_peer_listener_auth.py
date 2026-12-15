import asyncio
import hashlib
import json
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.agents.inbox.owner_write import OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import NodeKey
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.owner_boot import (
    OwnerLocalBoot,
    with_host_local_aliases,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    NodeConfig,
    PeerConfig,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.migrate import (
    ensure_host_db,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.sync_route import (
    host_sync_peer_route,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.listener import (
    PeerRoute,
    serve_peer_listener,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.operator_wire import (
    OperatorPeerGrant,
    permits_operator_payload,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.owner_status import (
    HostStatusPeer,
    HostStatusService,
)
from services.agent_runner.agent_host.invocation.owner_runtime.routes import (
    LocalRoutes,
    local_operator_routes,
)
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnResult,
)
from services.agent_runner.agent_host.lifecycle.instance import take_instance_lock

_TOKEN = "cluster-bearer-token-fixture-0123456789abcdef"  # noqa: S105


async def _ok(_body: bytes) -> tuple[int, bytes, str]:
    return (200, b'{"ok":true}', "application/json")


async def _wait_ready(client: httpx.AsyncClient, port: int) -> None:
    for _ in range(100):
        try:
            response = await client.get(f"http://127.0.0.1:{port}/healthz")
        except httpx.RequestError:
            await asyncio.sleep(0.02)
            continue
        if response.status_code == 200:
            return
    pytest.fail("peer listener did not become ready")


@pytest.mark.parametrize("require_auth", [False, True])
async def test_peer_listener_optional_cluster_bearer_auth(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
    require_auth: bool,
) -> None:
    port = unused_tcp_port_factory()
    key = tmp_path / "node-key"
    _ = key.write_text(KEYS["mini"].private_bytes_raw().hex())
    key.chmod(0o600)
    token_file = tmp_path / "cluster-token"
    _ = token_file.write_text(_TOKEN)
    token_file.chmod(0o600)
    peer = PeerConfig(
        port=port,
        node_key_file=key,
        cluster_token_file=token_file if require_auth else None,
        endpoints={},
    )
    stop = asyncio.Event()
    digest = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest() if require_auth else None
    task = asyncio.create_task(
        serve_peer_listener(
            peer,
            tmp_path,
            LoadedCommit(source_root=tmp_path, sha="a" * 40),
            stop,
            (PeerRoute("/peer/ping", _ok, 1024),),
            poll_s=0.05,
            cluster_token_digest=digest,
        )
    )
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            await _wait_ready(client, port)
            unauth = await client.post(f"http://127.0.0.1:{port}/peer/ping", content=b"{}")
            if require_auth:
                assert unauth.status_code == 401
                wrong = await client.post(
                    f"http://127.0.0.1:{port}/peer/ping",
                    headers={"Authorization": "Bearer wrong-token-0123456789abcdef0123456789"},
                    content=b"{}",
                )
                assert wrong.status_code == 401
                authed = await client.post(
                    f"http://127.0.0.1:{port}/peer/ping",
                    headers={"Authorization": f"Bearer {_TOKEN}"},
                    content=b"{}",
                )
                assert authed.status_code == 200
            else:
                assert unauth.status_code == 200
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)


def test_node_config_ignores_legacy_cluster_read(tmp_path: Path) -> None:
    membership = signed_membership(nodes=(NodeKey("mini", public_key(KEYS["mini"])),))
    profile = {
        "node": "mini",
        "cluster": CLUSTER,
        "operator_key": public_key(KEYS["operator"]).hex(),
        "genesis_digest": verify_document(membership).revision.digest,
        "membership": [
            {
                "payload": membership.signing_bytes().decode(),
                "signature": membership.signature.hex(),
            }
        ],
        "agents": [],
        "port": 18281,
        "local_token_file": str(tmp_path / "node-token"),
        "cluster_read": {
            "expected_nodes": ["mini", "air"],
            "machine_paused": False,
            "machine_readers": {"51": ["agents"]},
        },
    }
    config = NodeConfig.model_validate_json(json.dumps(profile))
    assert config.node == "mini"
    assert config.operator_peer_grants == []


class _CompatWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _compat_writes(directory: Path) -> OwnerLocalWrites:
    (directory / str(AGENT)).mkdir(parents=True, exist_ok=True)
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = OwnerLocalNode(directory, directory / "node.db", log, "mini", False, 0, Lock())
    writes = OwnerLocalWrites(node, lambda _principal, agent: agent == AGENT, _CompatWake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    return writes


def test_owner_boot_mount_expands_host_local_aliases_and_validates_prefixes(
    tmp_path: Path,
) -> None:
    (tmp_path / "state" / "agents" / str(AGENT)).mkdir(parents=True)
    trust = verify_document(signed_membership())

    boot = OwnerLocalBoot(
        MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest),
        timeout_s=0,
        admit_inbound=lambda _principal, _agent: False,
        waker=_CompatWake(),
        bind_routes=lambda _writes: {
            ("POST", "/owner-local/ping"): _ok,
            ("POST", "/host-local/direct"): _ok,
        },
    )
    held = take_instance_lock(tmp_path)
    try:
        mounted = boot.mount(held, local_node="mini", darwin=False)
        assert mounted["POST", "/owner-local/ping"] is _ok
        assert mounted["POST", "/host-local/ping"] is _ok
        assert mounted["POST", "/host-local/direct"] is _ok
    finally:
        held.close()

    bad_home = tmp_path / "bad"
    (bad_home / "state" / "agents" / str(AGENT)).mkdir(parents=True)
    bad_boot = OwnerLocalBoot(
        MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest),
        timeout_s=0,
        admit_inbound=lambda _principal, _agent: False,
        waker=_CompatWake(),
        bind_routes=lambda _writes: {("POST", "/bad/ping"): _ok},
    )
    bad_held = take_instance_lock(bad_home)
    try:
        with pytest.raises(ValueError, match="/host-local/"):
            _ = bad_boot.mount(bad_held, local_node="mini", darwin=False)
    finally:
        bad_held.close()


async def test_local_routes_and_status_routes_accept_host_local_aliases(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    operator = OriginPrincipal(f"operator:{CLUSTER}")
    writes = _compat_writes(tmp_path)

    async def run_turn(_request: OwnerTurnInput) -> OwnerTurnResult:
        raise AssertionError("not executed")

    def prove(
        _agent: UUID, _session_id: str, _provider_turn_id: str | None, _key: str
    ) -> OwnerTurnResult:
        return OwnerTurnResult(
            harness="claude_code",
            session_id="s",
            provider_turn_id="t",
            evidence_ref="e",
            reply_ref="r",
        )

    turns = OwnerTurnExecutor(writes, run_turn, lambda: now)
    local_routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        operator,
        {},
        0,
        {},
        {},
        prove_reconciliation=prove,
    )
    route_map = local_operator_routes(local_routes, None, None)

    for suffix in (
        "inbox",
        "turns",
        "cancel",
        "roster",
        "timeline",
        "activity",
        "history",
        "background",
        "resolve-alias",
        "questions",
        "answer_questions",
        "steps",
        "operator-live-agents",
        "reconcile",
        "operator-scoped",
    ):
        assert (
            route_map["POST", f"/host-local/{suffix}"]
            is route_map["POST", f"/owner-local/{suffix}"]
        )

    roster_owner = await route_map["POST", "/owner-local/roster"](b"{}")
    roster_host = await route_map["POST", "/host-local/roster"](b"{}")
    assert roster_owner == roster_host
    assert roster_host[0] == 200

    op_uuid = UUID(bytes=blake2s(b"hello host-local", digest_size=16).digest(), version=4)
    inbox_payload = json.dumps(
        {
            "agent": str(AGENT),
            "operation_key": f"node-send-v2:{op_uuid}",
            "content": "hello host-local",
        }
    ).encode()
    inbox_host = await route_map["POST", "/host-local/inbox"](inbox_payload)
    inbox_owner = await route_map["POST", "/owner-local/inbox"](inbox_payload)
    assert inbox_host[0] == 200 and inbox_owner[0] == 200
    assert json.loads(inbox_host[1])["inbox_id"] == json.loads(inbox_owner[1])["inbox_id"]
    assert json.loads(inbox_host[1])["inserted"] is True
    assert json.loads(inbox_owner[1])["inserted"] is False


async def test_status_routes_and_operator_wire_accept_host_local_aliases(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    writes = _compat_writes(tmp_path)
    status_svc = HostStatusService(
        node="mini",
        read_trust=writes.read_membership_snapshot,
        clock=lambda: now,
        peer=None,
    )
    status_routes = status_svc.routes()
    assert await status_routes["POST", "/host-local/status"](b"{}") == await status_routes[
        "POST", "/owner-local/status"
    ](b"{}")
    assert await status_routes["POST", "/host-local/balances"](b"{}") == await status_routes[
        "POST", "/owner-local/balances"
    ](b"{}")

    expanded = with_host_local_aliases(
        {
            ("POST", "/owner-local/usage"): status_routes["POST", "/owner-local/status"],
            ("POST", "/owner-local/agents/runtime"): status_routes["POST", "/owner-local/balances"],
        }
    )
    assert ("POST", "/host-local/usage") in expanded
    assert ("POST", "/host-local/agents/runtime") in expanded

    grant = OperatorPeerGrant(
        domain="meiva.operator-peer-grant.v1",
        cluster=CLUSTER,
        ingress="air",
        audience="mini",
        agent=AGENT,
        generation=0,
        actions=("workspace_document", "workspace_files"),
    )
    assert permits_operator_payload(
        grant, "workspace_files", {"source_item_id": f"owner-doc:{AGENT}:0:to-user"}
    )
    assert permits_operator_payload(
        grant, "workspace_files", {"source_item_id": f"host-doc:{AGENT}:0:to-user"}
    )
    assert not permits_operator_payload(
        grant, "workspace_files", {"source_item_id": f"host-live:{AGENT}:0:1:1"}
    )


async def test_peer_listener_serves_host_local_and_owner_local_routes(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    key = tmp_path / "node-key"
    _ = key.write_text(KEYS["mini"].private_bytes_raw().hex())
    key.chmod(0o600)
    db_path = ensure_host_db(tmp_path / "state")
    peer_cfg = PeerConfig(port=port, node_key_file=key, cluster_token_file=None, endpoints={})
    exchange = AgentMessagePeerExchange(
        client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(404))),
        endpoint_for=lambda _n: httpx.URL("http://127.0.0.1:9999"),
    )
    status_peer = HostStatusPeer("mini", frozenset(), exchange, lambda: now)
    assert {r.path for r in status_peer.routes()} == {
        "/owner-local/status-peer",
        "/host-local/status-peer",
        "/owner-local/balances-peer",
        "/host-local/balances-peer",
    }

    stop = asyncio.Event()
    routes: tuple[PeerRoute | None, ...] = (
        *status_peer.routes(),
        host_sync_peer_route(db_path, local_host="mini"),
    )
    task = asyncio.create_task(
        serve_peer_listener(
            peer_cfg,
            tmp_path,
            LoadedCommit(source_root=tmp_path, sha="a" * 40),
            stop,
            routes,
            poll_s=0.05,
        )
    )
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            await _wait_ready(client, port)
            for path in ("/owner-local/status-peer", "/host-local/status-peer"):
                resp = await client.post(f"http://127.0.0.1:{port}{path}", content=b"{}")
                assert resp.status_code == 200
                assert resp.json() == {"ok": True}
            for path in ("/owner-local/host-sync", "/host-local/host-sync"):
                resp = await client.post(f"http://127.0.0.1:{port}{path}", content=b"{}")
                assert resp.status_code == 200
                assert resp.json()["host"] == "mini"
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
        await exchange.client.aclose()
