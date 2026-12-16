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

from base.agents.inbox.host_write import OriginPrincipal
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
from services.agent_runner.agent_host.invocation.host_boot import HostLocalBoot
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    NodeConfig,
    PeerConfig,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.sync_route import (
    host_sync_peer_route,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.host_status import (
    HostStatusPeer,
    HostStatusService,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.listener import (
    PeerRoute,
    StreamPeerRoute,
    serve_peer_listener,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_wire import (
    OperatorPeerGrant,
    permits_operator_payload,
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
from services.agent_runner.agent_host.lifecycle.instance import take_instance_lock
from services.agent_runner.host_deploy import (
    DEPLOY_PREPARE_PATH,
    DeployPrepareRequest,
    PeerDeployService,
    ReleaseAnnouncement,
    build_deploy_route_table,
    sign_release_announcement,
)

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


def _compat_writes(directory: Path) -> HostLocalWrites:
    (directory / str(AGENT)).mkdir(parents=True, exist_ok=True)
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = HostLocalNode(directory, directory / "node.db", log, "mini", False, 0, Lock())
    writes = HostLocalWrites(node, lambda _principal, agent: agent == AGENT, _CompatWake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    return writes


def test_host_boot_mount_requires_host_local_prefix(
    tmp_path: Path,
) -> None:
    (tmp_path / "state" / "agents" / str(AGENT)).mkdir(parents=True)
    trust = verify_document(signed_membership())

    boot = HostLocalBoot(
        MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest),
        timeout_s=0,
        admit_inbound=lambda _principal, _agent: False,
        waker=_CompatWake(),
        bind_routes=lambda _writes: {
            ("POST", "/host-local/direct"): _ok,
        },
    )
    held = take_instance_lock(tmp_path)
    try:
        mounted = boot.mount(held, local_node="mini", darwin=False)
        assert mounted["POST", "/host-local/direct"] is _ok
        # domain-owner-ok: verifies removed legacy /owner-local/ route is not mounted
        assert ("POST", "/owner-local/direct") not in mounted
    finally:
        held.close()

    # domain-owner-ok: verifies removed legacy /owner-local/ route is rejected
    for bad_path in ("/bad/ping", "/owner-local/ping"):
        bad_home = tmp_path / bad_path.strip("/").replace("/", "-")
        (bad_home / "state" / "agents" / str(AGENT)).mkdir(parents=True)
        bad_boot = HostLocalBoot(
            MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest),
            timeout_s=0,
            admit_inbound=lambda _principal, _agent: False,
            waker=_CompatWake(),
            bind_routes=lambda _writes, path=bad_path: {("POST", path): _ok},
        )
        bad_held = take_instance_lock(bad_home)
        try:
            with pytest.raises(ValueError, match="/host-local/"):
                _ = bad_boot.mount(bad_held, local_node="mini", darwin=False)
        finally:
            bad_held.close()


async def test_local_routes_and_status_routes_serve_host_local_only(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    operator = OriginPrincipal(f"operator:{CLUSTER}")
    writes = _compat_writes(tmp_path)

    async def run_turn(_request: HostTurnInput) -> HostTurnResult:
        raise AssertionError("not executed")

    def prove(
        _agent: UUID, _session_id: str, _provider_turn_id: str | None, _key: str
    ) -> HostTurnResult:
        return HostTurnResult(
            harness="claude_code",
            session_id="s",
            provider_turn_id="t",
            evidence_ref="e",
            reply_ref="r",
        )

    turns = HostTurnExecutor(writes, run_turn, lambda: now)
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
        assert ("POST", f"/host-local/{suffix}") in route_map
        # domain-owner-ok: verifies removed legacy /owner-local/ routes are not registered
        assert ("POST", f"/owner-local/{suffix}") not in route_map

    roster_host = await route_map["POST", "/host-local/roster"](b"{}")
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
    assert inbox_host[0] == 200
    assert json.loads(inbox_host[1])["inserted"] is True


async def test_status_routes_and_operator_wire_serve_host_local_only(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    writes = _compat_writes(tmp_path)
    status_svc = HostStatusService(
        node="mini",
        read_trust=writes.read_membership_snapshot,
        clock=lambda: now,
        peer=None,
    )
    status_routes = status_svc.routes()
    assert set(status_routes) == {
        ("POST", "/host-local/status"),
        ("POST", "/host-local/balances"),
    }
    assert (await status_routes["POST", "/host-local/status"](b"{}"))[0] == 200
    assert (await status_routes["POST", "/host-local/balances"](b"{}"))[0] == 200

    grant = OperatorPeerGrant(
        domain="meiva.operator-peer-grant.v1",
        cluster=CLUSTER,
        ingress="air",
        audience="mini",
        agent=AGENT,
        generation=0,
        actions=("workspace_document", "workspace_files"),
    )
    # domain-owner-ok: verifies removed legacy owner-doc: prefix is rejected
    assert not permits_operator_payload(
        grant, "workspace_files", {"source_item_id": f"owner-doc:{AGENT}:0:to-user"}
    )
    assert permits_operator_payload(
        grant, "workspace_files", {"source_item_id": f"host-doc:{AGENT}:0:to-user"}
    )
    assert not permits_operator_payload(
        grant, "workspace_files", {"source_item_id": f"host-live:{AGENT}:0:1:1"}
    )


async def test_peer_listener_serves_host_local_routes_only(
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
        "/host-local/status-peer",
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
            resp = await client.post(
                f"http://127.0.0.1:{port}/host-local/status-peer", content=b"{}"
            )
            assert resp.status_code == 200
            assert resp.json() == {"ok": True}
            resp = await client.post(f"http://127.0.0.1:{port}/host-local/host-sync", content=b"{}")
            assert resp.status_code == 200
            assert resp.json()["host"] == "mini"
            # domain-owner-ok: verifies removed legacy /owner-local/ peer routes return 404
            for legacy in ("/owner-local/status-peer", "/owner-local/host-sync"):
                resp = await client.post(f"http://127.0.0.1:{port}{legacy}", content=b"{}")
                assert resp.status_code == 404
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
        await exchange.client.aclose()


async def test_node_config_deploy_and_peer_listener_routes(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    membership = signed_membership(
        nodes=(NodeKey("air", public_key(KEYS["air"])), NodeKey("mini", public_key(KEYS["mini"])))
    )
    trust = verify_document(membership)
    base_doc: dict[str, object] = {
        "node": "mini",
        "cluster": CLUSTER,
        "operator_key": public_key(KEYS["operator"]).hex(),
        "genesis_digest": trust.revision.digest,
        "membership": [
            {
                "payload": membership.signing_bytes().decode(),
                "signature": membership.signature.hex(),
            }
        ],
        "agents": [],
        "port": 18281,
        "local_token_file": str(tmp_path / "node-token"),
    }
    assert NodeConfig.model_validate_json(json.dumps(base_doc)).deploy is None
    with_deploy = NodeConfig.model_validate_json(
        json.dumps(
            {
                **base_doc,
                "deploy": {
                    "python_bin": "/opt/homebrew/bin/python3.12",
                    "uv_bin": "/opt/homebrew/bin/uv",
                    "node_bin": "/opt/homebrew/bin/node",
                    "pnpm_bin": "/opt/homebrew/bin/pnpm",
                    "host_label": "io.meiva.host.mini",
                    "web_label": "io.meiva.web.mini",
                    "controller_nodes": ["air"],
                },
            }
        )
    )
    assert with_deploy.deploy is not None
    assert with_deploy.deploy.controller_nodes == ("air",)

    port = unused_tcp_port_factory()
    key_file = tmp_path / "node-key.hex"
    _ = key_file.write_text(KEYS["mini"].private_bytes_raw().hex())
    key_file.chmod(0o600)
    svc = PeerDeployService(
        host_home=tmp_path,
        config_path=tmp_path / "node.json",
        user_home=tmp_path,
        local_node="mini",
        port=18281,
        uid=501,
        darwin=False,
        deploy_config=None,
        read_trust=lambda: trust,
        clock=lambda: now,
        mint_nonce=lambda: "n-listener-1",
    )
    routes = tuple(StreamPeerRoute(p, h, lim) for p, h, lim in build_deploy_route_table(svc))
    stop = asyncio.Event()
    task = asyncio.create_task(
        serve_peer_listener(
            PeerConfig(port=port, node_key_file=key_file, cluster_token_file=None, endpoints={}),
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
            ann = ReleaseAnnouncement(
                cluster=CLUSTER,
                release_id="rel-rt-check",
                commit_sha="b" * 40,
                backend_tar_sha256="c" * 64,
                backend_tar_bytes=12,
                components=("backend",),
                source_node="air",
                issued_at_ms=int(now.timestamp() * 1000),
                expires_at_ms=int(now.timestamp() * 1000) + 60_000,
                nonce="nonce-rt-01",
            )
            prep = DeployPrepareRequest(
                signed_announcement=sign_release_announcement(
                    ann, KEYS["air"].sign, signer_kind="node", signer_node="air"
                )
            )
            resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_PREPARE_PATH}",
                content=prep.model_dump_json().encode(),
            )
            assert resp.status_code == 403
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
