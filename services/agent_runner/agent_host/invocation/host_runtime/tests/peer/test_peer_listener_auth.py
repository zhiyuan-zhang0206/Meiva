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
from pydantic import TypeAdapter, ValidationError

from base.agents.inbox.host_write import OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.api_contracts.agent_contract import Harness
from base.api_contracts.inbox_delivery import InboxDelivery
from base.api_contracts.status import HostUsageRequest
from base.api_contracts.web.attention import AttentionFocusIn
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.daemon.health import RouteHandler
from base.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalBoot,
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.operator.capability import (
    OperatorAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.operator.contracts import (
    OperatorSubmit,
)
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
    DEPLOY_ACTIVATE_PATH,
    DEPLOY_BUNDLE_PATH,
    DEPLOY_PREPARE_PATH,
    DEPLOY_STATUS_PATH,
    DeployActionRequest,
    DeployPrepareRequest,
    LocalDeployConfig,
    PeerDeployService,
    ReleaseAnnouncement,
    build_deploy_route_table,
)

_TOKEN = "cluster-bearer-token-fixture-0123456789abcdef"  # noqa: S105
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()
_AUTH = {"Authorization": f"Bearer {_TOKEN}"}
_OBJECT: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])


def _peer_config(port: int, home: Path) -> PeerConfig:
    return PeerConfig(
        port=port,
        cluster_token_file=home / "cluster-token",
        endpoints={},
    )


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


async def test_peer_listener_requires_the_cluster_bearer_token(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    port = unused_tcp_port_factory()
    token_file = tmp_path / "cluster-token"
    _ = token_file.write_text(_TOKEN)
    token_file.chmod(0o600)
    peer = PeerConfig(port=port, cluster_token_file=token_file, endpoints={})
    stop = asyncio.Event()
    digest = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()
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
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)


def test_node_config_rejects_legacy_cluster_read(tmp_path: Path) -> None:
    profile: dict[str, object] = {
        "node": "mini",
        "cluster": CLUSTER,
        "port": 18281,
        "local_token_file": str(tmp_path / "node-token"),
    }
    assert NodeConfig.model_validate_json(json.dumps(profile)).node == "mini"
    retired: dict[str, object] = {
        **profile,
        "cluster_read": {
            "expected_nodes": ["mini", "air"],
            "machine_paused": False,
            "machine_readers": {"51": ["agents"]},
        },
    }
    with pytest.raises(ValidationError, match="cluster_read"):
        _ = NodeConfig.model_validate_json(json.dumps(retired))
    with pytest.raises(ValidationError, match="operator_peer_grants"):
        _ = NodeConfig.model_validate_json(json.dumps({**profile, "operator_peer_grants": []}))


class _CompatWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _compat_writes(directory: Path) -> HostLocalWrites:
    (directory / str(AGENT)).mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        directory,
        directory / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        0,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _principal, agent: agent == AGENT, _CompatWake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def test_host_boot_mount_requires_host_local_prefix(
    tmp_path: Path,
) -> None:
    (tmp_path / "state" / "agents" / str(AGENT)).mkdir(parents=True)

    boot = HostLocalBoot(
        CLUSTER,
        frozenset({"mini", "air"}),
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
    finally:
        held.close()

    for bad_path in ("/bad/ping",):
        bad_home = tmp_path / bad_path.strip("/").replace("/", "-")
        (bad_home / "state" / "agents" / str(AGENT)).mkdir(parents=True)
        bad_boot = HostLocalBoot(
            CLUSTER,
            frozenset({"mini", "air"}),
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
        projection=ProjectionReader(writes, now=lambda: now),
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
        "questions",
        "answer_questions",
        "steps",
        "reconcile",
        "operator-scoped",
    ):
        assert ("POST", f"/host-local/{suffix}") in route_map

    assert ("POST", "/host-local/operator-live-agents") not in route_map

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

    watch = await route_map["POST", "/host-local/timeline"](
        json.dumps({"agent": str(AGENT), "watch": {"cursor": None}}).encode()
    )
    assert watch[0] == 400
    assert json.loads(watch[1]) == {"error": "invalid request payload"}


async def test_operator_submit_accepts_queue_delivery_and_rejects_unknown(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    operator = OriginPrincipal(f"operator:{CLUSTER}")
    writes = _compat_writes(tmp_path)

    async def run_turn(_request: HostTurnInput) -> HostTurnResult:
        raise AssertionError("not executed")

    turns = HostTurnExecutor(writes, run_turn, lambda: now)
    routes = local_operator_routes(
        LocalRoutes(
            writes,
            turns,
            {AGENT: Harness.CLAUDE_CODE},
            operator,
            projection=ProjectionReader(writes, now=lambda: now),
        ),
        None,
        None,
    )
    payload = {
        "agent": str(AGENT),
        "operation_key": "queue-delivery-1",
        "content": "wait for the next turn",
        "delivery": "queue",
    }
    response = await routes["POST", "/host-local/inbox"](json.dumps(payload).encode())
    assert response[0] == 200
    receipt = _OBJECT.validate_json(response[1])
    inbox_id = receipt["inbox_id"]
    assert isinstance(inbox_id, int)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, inbox_id)
    assert fact is not None and fact.delivery is InboxDelivery.QUEUE

    unknown = await routes["POST", "/host-local/inbox"](
        json.dumps({**payload, "operation_key": "queue-delivery-2", "delivery": "later"}).encode()
    )
    assert unknown[0] == 400

    submitted = OperatorSubmit.model_validate_json(json.dumps(payload))
    assert submitted.delivery is InboxDelivery.QUEUE
    default = OperatorSubmit.model_validate_json(
        json.dumps({key: value for key, value in payload.items() if key != "delivery"})
    )
    assert default.delivery is None
    with pytest.raises(ValidationError):
        _ = OperatorSubmit.model_validate_json(json.dumps({**payload, "delivery": "later"}))

    default_response = await routes["POST", "/host-local/inbox"](
        json.dumps(
            {
                "agent": str(AGENT),
                "operation_key": "queue-delivery-default",
                "content": "default delivery",
            }
        ).encode()
    )
    assert default_response[0] == 200
    default_id = _OBJECT.validate_json(default_response[1])["inbox_id"]
    assert isinstance(default_id, int)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        default_fact = read_inbound_fact(conn, AGENT, default_id)
    assert default_fact is not None and default_fact.delivery is InboxDelivery.STEER


def _mounted_status_routes(
    tmp_path: Path, now: datetime
) -> tuple[dict[tuple[str, str], RouteHandler], list[HostUsageRequest]]:
    status_svc = HostStatusService(
        node="mini",
        known_hosts=frozenset({"mini", "air"}),
        clock=lambda: now,
        peer=None,
    )
    operator = OriginPrincipal(f"operator:{CLUSTER}")
    writes = _compat_writes(tmp_path)
    usage_calls: list[HostUsageRequest] = []

    async def usage(request: HostUsageRequest) -> tuple[int, bytes, str]:
        usage_calls.append(request)
        return 200, b'{"usage":true}', "application/json"

    async def focus(_request: AttentionFocusIn) -> tuple[int, bytes, str]:
        return 202, b'{"accepted":true}', "application/json"

    async def run_turn(_request: HostTurnInput) -> HostTurnResult:
        raise AssertionError("not executed")

    turns = HostTurnExecutor(writes, run_turn, lambda: now)
    access = OperatorAccess(
        status=status_svc.read,
        balances=status_svc.read_balances,
        usage=usage,
    )
    route_map = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        operator,
        projection=ProjectionReader(writes, now=lambda: now),
        operator_access=access,
        attention_focus=focus,
    ).build(None)
    return route_map, usage_calls


_STATUS_PATHS = ("/status", "/balances", "/usage", "/attention-focus")


def _assert_operator_paths(route_map: dict[tuple[str, str], RouteHandler]) -> None:
    paths = {
        operation.operator.local_path
        for operation in OPERATIONS
        if operation.operator is not None and operation.operator.local_path is not None
    }
    assert set(_STATUS_PATHS) <= paths
    for path in _STATUS_PATHS:
        assert ("POST", f"/host-local{path}") in route_map


async def test_status_routes_and_operator_wire_serve_host_local_only(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    route_map, usage_calls = _mounted_status_routes(tmp_path, now)
    _assert_operator_paths(route_map)

    assert (await route_map["POST", "/host-local/status"](b"{}"))[0] == 200
    assert (await route_map["POST", "/host-local/balances"](b"{}"))[0] == 200
    assert (await route_map["POST", "/host-local/usage"](b'{"hours":24}'))[0] == 200
    assert (
        await route_map["POST", "/host-local/attention-focus"](
            b'{"client_id":"tab-a","agent_id":null}'
        )
    )[0] == 202

    assert (await route_map["POST", "/host-local/status"](b" { } "))[0] == 200
    assert (await route_map["POST", "/host-local/balances"](b" { } "))[0] == 200
    assert usage_calls == [HostUsageRequest(hours=24)]


async def test_status_routes_refuse_malformed_bodies(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    route_map, usage_calls = _mounted_status_routes(tmp_path, now)
    for path, body in (
        ("/status", b'{"x":1}'),
        ("/balances", b"{"),
        ("/usage", b'{"hours":2}'),
        ("/attention-focus", b'{"client_id":"","agent_id":0}'),
    ):
        status, raw, _ = await route_map["POST", f"/host-local{path}"](body)
        assert status == 400, path
        assert json.loads(raw) == {"error": "invalid request payload"}, path
    assert usage_calls == []


async def test_peer_listener_serves_host_local_routes_only(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    db_path = ensure_host_db(tmp_path / "state")
    peer_cfg = _peer_config(port, tmp_path)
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
            cluster_token_digest=_TOKEN_DIGEST,
        )
    )
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False, headers=_AUTH) as client:
            await _wait_ready(client, port)
            resp = await client.post(
                f"http://127.0.0.1:{port}/host-local/status-peer", content=b"{}"
            )
            assert resp.status_code == 200
            assert resp.json() == {"ok": True}
            resp = await client.post(f"http://127.0.0.1:{port}/host-local/host-sync", content=b"{}")
            assert resp.status_code == 200
            assert resp.json()["host"] == "mini"
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
        await exchange.client.aclose()


async def test_node_config_deploy_and_peer_listener_routes(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    base_doc: dict[str, object] = {
        "node": "mini",
        "cluster": CLUSTER,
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
                },
            }
        )
    )
    assert with_deploy.deploy is not None

    port = unused_tcp_port_factory()
    svc = PeerDeployService(
        host_home=tmp_path,
        config_path=tmp_path / "node.json",
        user_home=tmp_path,
        local_node="mini",
        port=18281,
        uid=501,
        deploy_config=None,
        supervisor=FakeProcessSupervisor(),
        clock=lambda: now,
    )
    routes = tuple(StreamPeerRoute(p, h, lim) for p, h, lim in build_deploy_route_table(svc))
    stop = asyncio.Event()
    task = asyncio.create_task(
        serve_peer_listener(
            _peer_config(port, tmp_path),
            tmp_path,
            LoadedCommit(source_root=tmp_path, sha="a" * 40),
            stop,
            routes,
            poll_s=0.05,
            cluster_token_digest=_TOKEN_DIGEST,
        )
    )
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False, headers=_AUTH) as client:
            await _wait_ready(client, port)
            ann = ReleaseAnnouncement(
                release_id="rel-rt-check",
                commit_sha="b" * 40,
                bundle_sha256="c" * 64,
                bundle_bytes=12,
                source_node="air",
            )
            prep = DeployPrepareRequest(announcement=ann)
            resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_PREPARE_PATH}",
                content=prep.model_dump_json().encode(),
            )
            assert resp.status_code == 403
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)


async def test_deploy_routes_require_the_cluster_bearer_token(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    deploy_cfg = LocalDeployConfig(
        python_bin=tmp_path / "python",
        uv_bin=tmp_path / "uv",
        host_label="io.meiva.host.mini",
    )
    svc = PeerDeployService(
        host_home=tmp_path,
        config_path=tmp_path / "node.json",
        user_home=tmp_path,
        local_node="mini",
        port=18281,
        uid=501,
        deploy_config=deploy_cfg,
        supervisor=FakeProcessSupervisor(),
        clock=lambda: now,
    )
    routes = tuple(
        StreamPeerRoute(path, handler, limit)
        for path, handler, limit in build_deploy_route_table(svc)
    )
    announcement = ReleaseAnnouncement(
        release_id="rel-auth-check",
        commit_sha="b" * 40,
        bundle_sha256="c" * 64,
        bundle_bytes=12,
        source_node="air",
    )
    requests = {
        DEPLOY_BUNDLE_PATH: DeployActionRequest(
            target_node="mini", action="bundle", release_id="rel-auth-check"
        )
        .model_dump_json()
        .encode(),
        DEPLOY_PREPARE_PATH: DeployPrepareRequest(announcement=announcement)
        .model_dump_json()
        .encode(),
        DEPLOY_ACTIVATE_PATH: DeployActionRequest(
            target_node="mini", action="activate", release_id="rel-auth-check"
        )
        .model_dump_json()
        .encode(),
        DEPLOY_STATUS_PATH: DeployActionRequest(
            target_node="mini", action="status", release_id="rel-auth-check"
        )
        .model_dump_json()
        .encode(),
    }
    stop = asyncio.Event()
    task = asyncio.create_task(
        serve_peer_listener(
            _peer_config(port, tmp_path),
            tmp_path,
            LoadedCommit(source_root=tmp_path, sha="a" * 40),
            stop,
            routes,
            poll_s=0.05,
            cluster_token_digest=_TOKEN_DIGEST,
        )
    )
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            await _wait_ready(client, port)
            for path, payload in requests.items():
                no_token = await client.post(f"http://127.0.0.1:{port}{path}", content=payload)
                assert no_token.status_code == 401
                wrong_token = await client.post(
                    f"http://127.0.0.1:{port}{path}",
                    headers={"Authorization": "Bearer wrong-token-0123456789abcdef0123456789"},
                    content=payload,
                )
                assert wrong_token.status_code == 401

            for path, action, wrong_action in (
                (DEPLOY_BUNDLE_PATH, "bundle", "activate"),
                (DEPLOY_ACTIVATE_PATH, "activate", "status"),
                (DEPLOY_STATUS_PATH, "status", "activate"),
            ):
                wrong_target = DeployActionRequest.model_validate(
                    {"target_node": "air", "action": action, "release_id": "rel-auth-check"}
                )
                target_resp = await client.post(
                    f"http://127.0.0.1:{port}{path}",
                    headers=_AUTH,
                    content=wrong_target.model_dump_json().encode(),
                )
                assert target_resp.status_code == 403
                wrong_action_req = DeployActionRequest.model_validate(
                    {"target_node": "mini", "action": wrong_action, "release_id": "rel-auth-check"}
                )
                action_resp = await client.post(
                    f"http://127.0.0.1:{port}{path}",
                    headers=_AUTH,
                    content=wrong_action_req.model_dump_json().encode(),
                )
                assert action_resp.status_code == 400

            malformed_prepare = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_PREPARE_PATH}",
                headers=_AUTH,
                content=b"{}",
            )
            assert malformed_prepare.status_code == 400
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
