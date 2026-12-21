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

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.host.status import HostUsageRequest
from base.daemon.health import RouteHandler
from base.native_process.loaded_commit import LoadedCommit
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalBoot,
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import OPERATIONS
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    UserSubmit,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import NodeConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import (
    LocalRoutes,
    local_user_routes,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    HostStatusService,
)
from meiva_meta_harness.agent_host.lifecycle.instance import take_instance_lock
from meiva_meta_harness.browser_http.contracts.attention import AttentionFocusIn
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.config import FleetBootstrap, PeerConfig
from meiva_meta_harness.fleet.host_status import HostStatusPeer
from meiva_meta_harness.fleet.listener import (
    PeerRoute,
    StreamPeerRoute,
    serve_peer_listener,
)
from meiva_meta_harness.fleet.ops.peer_routes import PeerDeployService, build_deploy_route_table
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy import (
    DEPLOY_ACTIVATE_PATH,
    DEPLOY_BUNDLE_PATH,
    DEPLOY_PREPARE_PATH,
    DEPLOY_STATUS_PATH,
    DeployActionRequest,
    DeployPrepareRequest,
    HostUnitConfig,
    LocalDeployConfig,
    ReleaseAnnouncement,
)

_TOKEN = "cluster-bearer-token-fixture-0123456789abcdef"  # noqa: S105
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()
_AUTH = {"Authorization": f"Bearer {_TOKEN}"}
_OBJECT: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])


def _peer_config(port: int, home: Path) -> PeerConfig:
    del home
    return PeerConfig(
        port=port,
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
    token_file = tmp_path / "meiva.token"
    _ = token_file.write_text(_TOKEN)
    token_file.chmod(0o600)
    peer = PeerConfig(port=port, endpoints={})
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
    }
    assert FleetBootstrap.model_validate_json(json.dumps(profile)).node == "mini"
    retired: dict[str, object] = {
        **profile,
        "cluster_read": {
            "expected_nodes": ["mini", "air"],
            "machine_paused": False,
            "machine_readers": {"51": ["agents"]},
        },
    }
    with pytest.raises(ValidationError, match="cluster_read"):
        _ = FleetBootstrap.model_validate_json(json.dumps(retired))
    with pytest.raises(ValidationError, match="user_peer_grants"):
        _ = FleetBootstrap.model_validate_json(json.dumps({**profile, "user_peer_grants": []}))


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
    user = OriginPrincipal(f"user:{CLUSTER}")
    writes = _compat_writes(tmp_path)

    turns = RecordedTurns()
    local_routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        user,
        projection=ProjectionReader(writes, now=lambda: now),
    )
    route_map = local_user_routes(local_routes, None, None)

    for suffix in (
        "inbox",
        "cancel",
        "roster",
        "timeline",
        "activity",
        "history",
        "questions",
        "answer_questions",
        "steps",
        "user-scoped",
    ):
        assert ("POST", f"/host-local/{suffix}") in route_map

    assert ("POST", "/host-local/turns") not in route_map
    assert ("POST", "/host-local/user-live-agents") not in route_map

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


async def test_user_submit_accepts_queue_delivery_and_rejects_unknown(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    user = OriginPrincipal(f"user:{CLUSTER}")
    writes = _compat_writes(tmp_path)

    turns = RecordedTurns()
    routes = local_user_routes(
        LocalRoutes(
            writes,
            turns,
            {AGENT: Harness.CLAUDE_CODE},
            user,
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

    submitted = UserSubmit.model_validate_json(json.dumps(payload))
    assert submitted.delivery is InboxDelivery.QUEUE
    default = UserSubmit.model_validate_json(
        json.dumps({key: value for key, value in payload.items() if key != "delivery"})
    )
    assert default.delivery is None
    with pytest.raises(ValidationError):
        _ = UserSubmit.model_validate_json(json.dumps({**payload, "delivery": "later"}))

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
    user = OriginPrincipal(f"user:{CLUSTER}")
    writes = _compat_writes(tmp_path)
    usage_calls: list[HostUsageRequest] = []

    async def usage(request: HostUsageRequest) -> tuple[int, bytes, str]:
        usage_calls.append(request)
        return 200, b'{"usage":true}', "application/json"

    async def focus(_request: AttentionFocusIn) -> tuple[int, bytes, str]:
        return 202, b'{"accepted":true}', "application/json"

    turns = RecordedTurns()
    access = UserAccess(
        status=status_svc.read,
        balances=status_svc.read_balances,
        usage=usage,
    )
    route_map = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        user,
        projection=ProjectionReader(writes, now=lambda: now),
        user_access=access,
        attention_focus=focus,
    ).build(None)
    return route_map, usage_calls


_STATUS_PATHS = ("/status", "/balances", "/usage", "/attention-focus")


def _assert_user_route_paths(route_map: dict[tuple[str, str], RouteHandler]) -> None:
    paths = {
        operation.user.local_path
        for operation in OPERATIONS
        if operation.user is not None and operation.user.local_path is not None
    }
    assert set(_STATUS_PATHS) <= paths
    for path in _STATUS_PATHS:
        assert ("POST", f"/host-local{path}") in route_map


async def test_status_routes_and_user_wire_serve_host_local_only(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    route_map, usage_calls = _mounted_status_routes(tmp_path, now)
    _assert_user_route_paths(route_map)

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
    peer_cfg = _peer_config(port, tmp_path)
    exchange = AgentMessagePeerExchange(
        client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(404))),
        endpoint_for=lambda _n: httpx.URL("http://127.0.0.1:9999"),
    )
    status_peer = HostStatusPeer("mini", frozenset({"air"}), exchange, lambda: now)
    assert {r.path for r in status_peer.routes()} == {
        "/host-local/status-peer",
        "/host-local/balances-peer",
    }

    stop = asyncio.Event()
    routes: tuple[PeerRoute | None, ...] = (*status_peer.routes(),)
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
            resp = await client.post(f"http://127.0.0.1:{port}/host-local/status-peer", json={})
            assert resp.status_code == 200
            assert resp.json() == {"ok": True, "node": "mini", "harnesses": []}
            resp = await client.post(f"http://127.0.0.1:{port}/host-local/host-sync", json={})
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
    base_doc: dict[str, object] = {
        "node": "mini",
        "cluster": CLUSTER,
        "port": 18281,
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
                    "host": {"browser_session_db": str(tmp_path / "sessions.sqlite3")},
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
        host=HostUnitConfig(browser_session_db=tmp_path / "sessions.sqlite3"),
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


def test_fleet_bootstrap_rejects_root_port_collisions(tmp_path: Path) -> None:
    deploy: dict[str, object] = {
        "python_bin": "/opt/homebrew/bin/python3.12",
        "uv_bin": "/opt/homebrew/bin/uv",
        "host_label": "io.meiva.host.mini",
        "host": {"browser_session_db": str(tmp_path / "sessions.sqlite3")},
    }
    base: dict[str, object] = {"node": "mini", "cluster": CLUSTER, "port": 18281}
    with pytest.raises(ValueError, match=r"deploy\.root_port must be distinct from local port"):
        _ = FleetBootstrap.model_validate_json(
            json.dumps({**base, "deploy": {**deploy, "root_port": 18281}})
        )
    with pytest.raises(ValueError, match=r"deploy\.root_port must be distinct from peer\.port"):
        _ = FleetBootstrap.model_validate_json(
            json.dumps(
                {
                    **base,
                    "peer": {"host": "127.0.0.1", "port": 18442, "endpoints": {}},
                    "deploy": {**deploy, "root_port": 18442},
                }
            )
        )
