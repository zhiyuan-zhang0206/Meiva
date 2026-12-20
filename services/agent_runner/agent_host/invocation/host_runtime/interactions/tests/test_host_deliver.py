from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_roster import AgentDirectoryQuery
from base.api_contracts.inbox_delivery import InboxDelivery
from base.api_contracts.live_chat import AttachedRunStatus
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import PeerHTTPStatusError
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.peer import (
    send_external_message,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.service import (
    ExternalCaller,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    recorded_schedule_engine,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    DirectoryFacts,
    PeerConfig,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    AgentSummaryInput,
    HostSyncClient,
    PeerSyncTarget,
    ensure_host_db,
    host_db_connection,
    upsert_local_agent_summary,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.timeline_turn import (
    render_timeline_entry,
    timeline_sender_lookup,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_label import write_label
from services.agent_runner.agent_host.invocation.host_runtime.peer.host_deliver import (
    HOST_DELIVER_PATH,
    HostDeliverClient,
    HostDeliverReply,
    host_deliver_peer_route,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.peer_worker import (
    serve_peer_worker,
    start_peer_worker,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.external_mcp import EventHub

_OBJ = TypeAdapter(dict[str, object])
_TOKEN = "cluster-bearer-token-host-deliver-0123456789"  # noqa: S105


async def _unavailable_status(_cascade: str) -> AttachedRunStatus:
    return "unavailable"


class _WakeRecorder:
    def __init__(self) -> None:
        self.woken: list[UUID] = []

    def wake(self, agent: UUID) -> None:
        self.woken.append(agent)


def _setup_host(
    directory: Path, *, node_name: str = "mini", revoked: frozenset[str] = frozenset()
) -> tuple[HostLocalWrites, _WakeRecorder]:
    (directory / str(AGENT)).mkdir(parents=True, exist_ok=True)
    waker = _WakeRecorder()
    writes = HostLocalWrites(
        HostLocalNode(
            directory,
            directory / "host.db",
            CLUSTER,
            frozenset({"mini", "air"}),
            node_name,
            False,
            2.0,
            Lock(),
        ),
        lambda principal, agent: (
            agent == AGENT and principal.value.startswith(("external:", "agent:"))
        ),
        waker,
    )
    if node_name == "mini":
        writes.activate(AGENT)
        record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes, waker


def _route_transport(
    handler: Callable[[bytes], Awaitable[tuple[int, bytes, str]]],
) -> httpx.MockTransport:
    async def dispatch(request: httpx.Request) -> httpx.Response:
        assert request.url.path == HOST_DELIVER_PATH
        status, body, content_type = await handler(request.content)
        return httpx.Response(
            status_code=status,
            stream=httpx.ByteStream(body),
            headers={"Content-Type": content_type},
        )

    return httpx.MockTransport(dispatch)


def _raw_envelope(
    *,
    sender_node: str = "air",
    target_agent: str = str(AGENT),
    sender_principal: str = "external:0190a000-0000-7000-8000-000000000901",
    operation_key: str = "op-1",
    kind: str = "chat",
    content: str = "hello",
    payload_json: str | None = None,
    delivery: str | None = None,
) -> bytes:
    envelope: dict[str, object] = {
        "sender_node": sender_node,
        "target_agent": target_agent,
        "sender_principal": sender_principal,
        "operation_key": operation_key,
        "kind": kind,
        "content": content,
        "payload_json": payload_json,
    }
    if delivery is not None:
        envelope["delivery"] = delivery
    return json.dumps(envelope).encode("utf-8")


async def _wait_ready(client: httpx.AsyncClient, port: int) -> None:
    for _ in range(100):
        try:
            resp = await client.get(f"http://127.0.0.1:{port}/healthz")
        except httpx.RequestError:
            await asyncio.sleep(0.02)
            continue
        if resp.status_code == 200:
            return
    pytest.fail("peer worker did not become ready")


async def _probe_peer_auth(port: int) -> None:
    url = f"http://127.0.0.1:{port}{HOST_DELIVER_PATH}"
    async with httpx.AsyncClient(timeout=2.0, trust_env=False) as probe:
        await _wait_ready(probe, port)
        assert (await probe.post(url, content=b"{}")).status_code == 401
        wrong = await probe.post(
            url,
            content=_raw_envelope(),
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert wrong.status_code == 401
        outsider = await probe.post(
            url,
            content=_raw_envelope(sender_node="evil"),
            headers={"Authorization": f"Bearer {_TOKEN}"},
        )
        assert outsider.status_code == 403


async def test_host_deliver_round_trip_and_idempotency(tmp_path: Path) -> None:
    writes, waker = _setup_host(tmp_path)
    route = host_deliver_peer_route(writes, local_node="mini")

    async def resolve(url: httpx.URL) -> httpx.URL:
        return url

    ext_uuid = "0190a000-0000-7000-8000-000000000901"
    meta = json.dumps(
        {"external_sender": {"alias": 9001, "label": "Duet", "uuid": ext_uuid}},
        separators=(",", ":"),
    )
    async with httpx.AsyncClient(transport=_route_transport(route.handler)) as http_client:
        deliver_client = HostDeliverClient(
            client=http_client,
            endpoints={"mini": httpx.URL("http://127.0.0.1:18282")},
            resolve_endpoint=resolve,
            local_node="air",
            bearer_token=_TOKEN,
        )
        first = await deliver_client.deliver(
            target_node="mini",
            target_agent=AGENT,
            sender_principal=f"external:{ext_uuid}",
            operation_key="ext-op-1",
            content="Check build",
            payload_json=meta,
        )
        assert first.delivered is True
        assert first.host == "mini"
        assert isinstance(first.inbox_id, int)
        assert waker.woken == [AGENT]

        replay = await deliver_client.deliver(
            target_node="mini",
            target_agent=AGENT,
            sender_principal=f"external:{ext_uuid}",
            operation_key="ext-op-1",
            content="Check build",
            payload_json=meta,
        )
        assert replay == first

        with pytest.raises(PeerHTTPStatusError) as conflict:
            _ = await deliver_client.deliver(
                target_node="mini",
                target_agent=AGENT,
                sender_principal=f"external:{ext_uuid}",
                operation_key="ext-op-1",
                content="Different content",
                payload_json=meta,
            )
        assert conflict.value.status == 409

    with read_transaction(tmp_path / str(AGENT) / "agent.db", timeout_s=2.0) as conn:
        row = object_of(
            conn.execute(
                "SELECT principal, content, payload_json, delivery FROM host_inbox WHERE id = ?",
                (first.inbox_id,),
            ).fetchone
        )
        assert row == (f"external:{ext_uuid}", "Check build", meta, "steer")


@pytest.mark.parametrize(
    ("delivery", "stored"),
    [
        (None, "steer"),
        (InboxDelivery.STEER, "steer"),
        (InboxDelivery.QUEUE, "queue"),
    ],
)
async def test_host_deliver_stores_the_chosen_delivery_and_rejects_unknown(
    tmp_path: Path, delivery: InboxDelivery | None, stored: str
) -> None:
    writes, _ = _setup_host(tmp_path)
    route = host_deliver_peer_route(writes, local_node="mini")

    async def resolve(url: httpx.URL) -> httpx.URL:
        return url

    async with httpx.AsyncClient(transport=_route_transport(route.handler)) as http_client:
        deliver_client = HostDeliverClient(
            client=http_client,
            endpoints={"mini": httpx.URL("http://127.0.0.1:18282")},
            resolve_endpoint=resolve,
            local_node="air",
            bearer_token=_TOKEN,
        )
        delivered = await deliver_client.deliver(
            target_node="mini",
            target_agent=AGENT,
            sender_principal="external:0190a000-0000-7000-8000-000000000901",
            operation_key=f"delivery-{delivery}",
            content="delivery choice",
            delivery=delivery,
        )

    with read_transaction(tmp_path / str(AGENT) / "agent.db", timeout_s=2.0) as conn:
        row = object_of(
            conn.execute(
                "SELECT delivery FROM host_inbox WHERE id = ?", (delivered.inbox_id,)
            ).fetchone
        )
    assert row == (stored,)
    status, _, _ = await route.handler(_raw_envelope(operation_key="bad", delivery="later"))
    assert status == 400


async def test_host_deliver_admits_only_members_for_agents_this_node_hosts(
    tmp_path: Path,
) -> None:
    writes, _ = _setup_host(tmp_path, revoked=frozenset({"laptop-air"}))
    route = host_deliver_peer_route(writes, local_node="mini")

    status, _, _ = await route.handler(b"not-json")
    assert status == 400

    status, _, _ = await route.handler(_raw_envelope(target_agent="not-a-uuid"))
    assert status == 400

    signed_obj = _OBJ.validate_json(_raw_envelope())
    signed_obj["signature_hex"] = "00"
    status, _, _ = await route.handler(json.dumps(signed_obj).encode("utf-8"))
    assert status == 400

    for outsider in ("laptop-air", "evil", "mini"):
        status, body, _ = await route.handler(_raw_envelope(sender_node=outsider))
        assert status == 403, outsider
        assert b"known cluster host" in body

    status, _, _ = await route.handler(_raw_envelope(sender_principal="rogue:user"))
    assert status == 403

    status, _, _ = await route.handler(_raw_envelope(target_agent=str(OTHER_AGENT)))
    assert status == 404

    record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
    status, body, _ = await route.handler(_raw_envelope())
    assert (status, json.loads(body)) == (
        421,
        {"code": "not_home", "host_node": "air"},
    )


async def test_host_deliver_retries_once_at_moved_agents_home(tmp_path: Path) -> None:
    sender, _ = _setup_host(tmp_path / "laptop-air", node_name="laptop-air")
    previous, _ = _setup_host(tmp_path / "air", node_name="air")
    current, _ = _setup_host(tmp_path / "mini")
    previous = replace(
        previous, node=replace(previous.node, known_hosts=frozenset({"air", "mini", "laptop-air"}))
    )
    current = replace(current, node=replace(current.node, known_hosts=previous.node.known_hosts))
    record_host(sender.node.host_db, AGENT, "air", local_node="laptop-air")
    record_host(previous.node.host_db, AGENT, "mini", local_node="air")
    routes = {
        "air": host_deliver_peer_route(previous, local_node="air"),
        "mini": host_deliver_peer_route(current, local_node="mini"),
    }
    attempts: list[tuple[str, str]] = []

    async def transport(request: httpx.Request) -> httpx.Response:
        node = request.url.host
        operation_key = _OBJ.validate_json(request.content)["operation_key"]
        attempts.append((node, str(operation_key)))
        status, body, _ = await routes[node].handler(request.content)
        return httpx.Response(status, content=body)

    async def resolve(url: httpx.URL) -> httpx.URL:
        return url

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        client = HostDeliverClient(
            http, {node: httpx.URL(f"http://{node}") for node in routes}, resolve, "laptop-air", "token"
        )
        receipt = await send_external_message(
            writes=sender,
            host_deliver=client.deliver,
            local_node="laptop-air",
            cluster_uuid=AGENT,
            principal=f"agent:{OTHER_AGENT}",
            op_key="moved-once",
            content="hello",
        )
    assert receipt is not None
    assert attempts == [("air", "moved-once"), ("mini", "moved-once")]


async def test_peer_worker_serves_host_deliver_over_http(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    mini_dir = tmp_path / "mini"
    air_dir = tmp_path / "air"
    mini_home = tmp_path / "mini-home"
    air_home = tmp_path / "air-home"
    for path in (mini_home, air_home):
        path.mkdir(parents=True, mode=0o700)
    mini_writes, mini_waker = _setup_host(mini_dir, node_name="mini")
    air_writes, _ = _setup_host(air_dir, node_name="air")
    mini_tok = mini_home / "cluster.token"
    air_tok = air_home / "cluster.token"
    _ = mini_tok.write_text(_TOKEN)
    _ = air_tok.write_text(_TOKEN)
    mini_tok.chmod(0o600)
    air_tok.chmod(0o600)

    port = unused_tcp_port_factory()
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    mini_peer_cfg = PeerConfig(
        port=port,
        cluster_token_file=mini_tok,
        endpoints={},
    )
    air_peer_cfg = PeerConfig(
        port=unused_tcp_port_factory(),
        cluster_token_file=air_tok,
        endpoints={"mini": f"http://127.0.0.1:{port}"},
    )
    stop = asyncio.Event()
    async with AsyncExitStack() as stack:
        mini_worker = await start_peer_worker(
            stack,
            mini_peer_cfg,
            mini_writes,
            mini_home,
            wake_outbox=lambda _a: None,
            clock=lambda: now,
        )
        air_worker = await start_peer_worker(
            stack,
            air_peer_cfg,
            air_writes,
            air_home,
            wake_outbox=lambda _a: None,
            clock=lambda: now,
        )
        assert mini_worker is not None and air_worker is not None
        assert air_worker.host_deliver is not None
        assert air_worker.host_deliver.bearer_token == _TOKEN
        task = asyncio.create_task(
            serve_peer_worker(
                mini_worker,
                mini_home,
                LoadedCommit(source_root=tmp_path, sha="a" * 40),
                stop,
                poll_s=0.05,
                user=None,
                clock=lambda: now,
            )
        )
        try:
            await _probe_peer_auth(port)
            res = await air_worker.host_deliver.deliver(
                target_node="mini",
                target_agent=AGENT,
                sender_principal="external:0190a000-0000-7000-8000-000000000901",
                operation_key="http-op-1",
                content="Over HTTP",
            )
            assert res.delivered is True
            assert res.host == "mini"
            assert mini_waker.woken == [AGENT]
        finally:
            stop.set()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5.0)


async def test_timeline_renders_external_sender_metadata_and_fallback_lookup(
    tmp_path: Path,
) -> None:
    writes, _ = _setup_host(tmp_path)
    ext_uuid = UUID("0190a000-0000-7000-8000-000000000901")
    ext_other = UUID("0190a000-0000-7000-8000-000000000902")

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("queued entries should not run")

    _ = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(f"external:{ext_uuid}"),
            OperationKey("op-with-payload"),
            "chat",
            "Cross host msg",
            json.dumps(
                {"external_sender": {"alias": 9001, "label": "Remote Duet", "uuid": str(ext_uuid)}}
            ),
        )
    )
    _ = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(f"external:{ext_other}"),
            OperationKey("op-without-payload"),
            "chat",
            "Local ext msg",
        )
    )
    _ = HostTurnExecutor(writes, execute, lambda: datetime(2026, 12, 15, tzinfo=UTC))
    reader = ProjectionReader(writes, now=lambda: datetime(2026, 12, 15, tzinfo=UTC))
    page = reader.read_candidates(
        AGENT,
        cursor=None,
        descending=False,
        limit=10,
        authorize=None,
        replay_work=False,
    )
    entries = [item for item in page if isinstance(item, ProjectedTimelineEntry)]
    assert len(page) == 2 and len(entries) == 2

    lookup = timeline_sender_lookup(
        lambda _agent: None,
        {},
        None,
        None,
        external_lookup=lambda uid: ("Local Duet", 9002) if uid == ext_other else (None, None),
    )
    by_content: dict[str, dict[str, object]] = {}
    for item in entries:
        rendered = await render_timeline_entry(
            reader, AGENT, item, OriginPrincipal("user:fixture"), None, sender_lookup=lookup
        )
        by_content[str(rendered["input"])] = rendered

    cross = by_content["Cross host msg"]
    assert cross["input_origin"] == f"agent:{ext_uuid}"
    assert cross["input_sender_alias"] == "9001"
    assert cross["input_sender_label"] == "Remote Duet"

    local = by_content["Local ext msg"]
    assert local["input_origin"] == f"agent:{ext_other}"
    assert local["input_sender_alias"] == "9002"
    assert local["input_sender_label"] == "Local Duet"


async def test_bridge_delivers_from_an_ordinary_identity_to_a_peer(tmp_path: Path) -> None:
    writes, _ = _setup_host(tmp_path)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    uuids = iter(UUID(f"0190a000-0000-7000-8000-{i:012d}") for i in range(910, 920))
    remote_uuid = UUID("0190a000-0000-7000-8000-000000000999")
    delivered_calls: list[dict[str, object]] = []

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("direct host_deliver fixture should not execute turns")

    async def fake_host_deliver(
        *,
        target_node: str,
        target_agent: UUID,
        sender_principal: str,
        operation_key: str,
        content: str,
        kind: str = "chat",
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
    ) -> HostDeliverReply:
        delivered_calls.append(
            {
                "target_node": target_node,
                "target_agent": target_agent,
                "sender_principal": sender_principal,
                "operation_key": operation_key,
                "content": content,
                "kind": kind,
                "payload_json": payload_json,
                "delivery": delivery,
            }
        )
        return HostDeliverReply(delivered=True, inbox_id=77, host=target_node)

    bridge = HostExternalMcpBridge(
        host_db_path=ensure_host_db(tmp_path / "state"),
        schedule_engine=recorded_schedule_engine(
            ensure_host_db(tmp_path / "state"), tmp_path / "state", lambda: now
        ),
        default_timezone="UTC",
        local_node="mini",
        darwin=False,
        clock=lambda: now,
        allocate_uuid=lambda: next(uuids),
        hub=EventHub(clock=lambda: now),
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        aliases=LegacyAgentAliases({405: AGENT}, {AGENT: 405}),
        delivery=HostTurnExecutor(writes, execute, lambda: now),
        projection=ProjectionReader(writes, now=lambda: now),
        attached_run_status=AttachedRunStatusReader(writes, _unavailable_status),
        host_deliver=fake_host_deliver,
    )
    with host_db_connection(bridge.host_db_path, darwin=False) as conn:
        _ = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(
                499,
                str(remote_uuid),
                "air",
                bridge.now_iso(),
                name="RemoteWorker",
                harness="claude_code",
                status="running",
            ),
        )
    caller = str(AGENT)

    result = await bridge.capabilities.send_message(
        499, "Direct cross-host ping", ExternalCaller(caller), operation_key="op-direct-1"
    )
    assert result.model_dump(mode="json") == {
        "uuid": str(remote_uuid),
        "alias": 499,
        "label": "RemoteWorker",
        "delivered": True,
        "inbox_id": 77,
    }
    assert len(delivered_calls) == 1
    call = delivered_calls[0]
    assert call["target_node"] == "air"
    assert call["target_agent"] == remote_uuid
    assert call["sender_principal"] == f"agent:{caller}"
    assert call["operation_key"] == "op-direct-1"
    assert call["content"] == "Direct cross-host ping"
    assert call["kind"] == "chat"
    assert call["payload_json"] is None
    assert call["delivery"] is None


async def test_bridge_syncs_configured_ordinary_labels(tmp_path: Path) -> None:
    writes, _ = _setup_host(tmp_path)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    cfg = AgentConfig(
        agent=AGENT,
        host_node="mini",
        workspace=tmp_path / "ws",
        activate=True,
        harness=Harness.ANTIGRAVITY,
        model="gemini-4-carbon",
        directory_facts=DirectoryFacts(
            label="Meiva Lead",
            spawner="agent:228",
            display_to_user=False,
            last_active_at=now,
        ),
    )

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("sync fixture should not execute turns")

    mini_bridge = HostExternalMcpBridge(
        host_db_path=ensure_host_db(tmp_path / "mini" / "state"),
        schedule_engine=recorded_schedule_engine(
            ensure_host_db(tmp_path / "mini" / "state"), tmp_path / "mini" / "state", lambda: now
        ),
        default_timezone="UTC",
        local_node="mini",
        darwin=False,
        clock=lambda: now,
        allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000009001"),
        hub=EventHub(clock=lambda: now),
        writes=writes,
        provider_roster={AGENT: Harness.ANTIGRAVITY},
        aliases=LegacyAgentAliases({405: AGENT}, {AGENT: 405}),
        delivery=HostTurnExecutor(writes, execute, lambda: now),
        projection=ProjectionReader(writes, now=lambda: now),
        attached_run_status=AttachedRunStatusReader(writes, _unavailable_status),
        configured_agents=(cfg,),
    )
    mini_page = await mini_bridge.capabilities.list_agents(
        AgentDirectoryQuery(display_to_user=False)
    )
    assert mini_page.total == 1
    assert mini_page.agents[0].model_dump() == {
        "alias": 405,
        "uuid": str(AGENT),
        "label": "Meiva Lead",
    }

    mini_bridge.seed_sync_state()
    mini_route = mini_bridge.sync_route()
    air_db = ensure_host_db(tmp_path / "air" / "state")

    async def sync_handler(request: httpx.Request) -> httpx.Response:
        status, body, content_type = await mini_route.handler(request.content)
        return httpx.Response(
            status, stream=httpx.ByteStream(body), headers={"Content-Type": content_type}
        )

    async def sync_air() -> dict[str, int]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(sync_handler)) as http_client:
            return await HostSyncClient(
                db_path=air_db,
                local_host="air",
                peers=(PeerSyncTarget("mini", httpx.URL("http://mini.ts.net:18282")),),
                client=http_client,
                clock=lambda: now,
            ).sync_all_once()

    assert await sync_air() == {"mini": 1}

    air_bridge = HostExternalMcpBridge(
        host_db_path=air_db,
        schedule_engine=recorded_schedule_engine(air_db, air_db.parent, lambda: now),
        default_timezone="UTC",
        local_node="air",
        darwin=False,
        clock=lambda: now,
        allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000009002"),
        hub=EventHub(clock=lambda: now),
        writes=writes,
        provider_roster={},
        aliases=None,
        delivery=HostTurnExecutor(writes, execute, lambda: now),
        projection=ProjectionReader(writes, now=lambda: now),
        attached_run_status=AttachedRunStatusReader(writes, _unavailable_status),
    )
    air_page = await air_bridge.capabilities.list_agents(AgentDirectoryQuery())
    assert air_page == mini_page
    machines = await air_bridge.capabilities.list_machines()
    mini_machine = next(m for m in machines if m["name"] == "mini")
    assert mini_machine["harnesses"] == ["antigravity"]
    await _relabel_reaches_both_hosts(writes, mini_bridge, air_bridge, sync_air)


async def _relabel_reaches_both_hosts(
    writes: HostLocalWrites,
    mini: HostExternalMcpBridge,
    air: HostExternalMcpBridge,
    sync_air: Callable[[], Awaitable[dict[str, int]]],
) -> None:
    """The user relabels the Agent on its own host; the summary is republished, so
    `list_agents` on both hosts shows the new label, not the configured birth label."""
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_label(conn, "Renamed")
    mini.seed_sync_state((AGENT,))
    mini_page = await mini.capabilities.list_agents(AgentDirectoryQuery(display_to_user=False))
    assert mini_page.agents[0].label == "Renamed"
    assert await sync_air() == {"mini": 1}
    air_page = await air.capabilities.list_agents(AgentDirectoryQuery())
    assert air_page == mini_page


async def test_bridge_ambiguous_alias_fails_fast_and_uuid_succeeds(tmp_path: Path) -> None:
    writes, _ = _setup_host(tmp_path)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    uuids = iter(UUID(f"0190a000-0000-7000-8000-{i:012d}") for i in range(950, 960))

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("collision fixture should not execute turns")

    bridge = HostExternalMcpBridge(
        host_db_path=ensure_host_db(tmp_path / "state"),
        schedule_engine=recorded_schedule_engine(
            ensure_host_db(tmp_path / "state"), tmp_path / "state", lambda: now
        ),
        default_timezone="UTC",
        local_node="mini",
        darwin=False,
        clock=lambda: now,
        allocate_uuid=lambda: next(uuids),
        hub=EventHub(clock=lambda: now),
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        aliases=LegacyAgentAliases({405: AGENT}, {AGENT: 405}),
        delivery=HostTurnExecutor(writes, execute, lambda: now),
        projection=ProjectionReader(writes, now=lambda: now),
        attached_run_status=AttachedRunStatusReader(writes, _unavailable_status),
    )
    caller_uuid = str(AGENT)
    assert await bridge.caller_exists(caller_uuid)

    peer_uuid = "0190a000-0000-7000-8000-000000009099"
    with host_db_connection(bridge.host_db_path, darwin=False) as conn:
        _ = upsert_local_agent_summary(
            conn,
            AgentSummaryInput(405, peer_uuid, "air", bridge.now_iso(), name="Peer"),
        )

    with pytest.raises(ValueError, match="UUID"):
        _ = await bridge.capabilities.read_peer_status(405, ExternalCaller(None))
    with pytest.raises(ValueError, match="UUID"):
        _ = await bridge.capabilities.send_message(
            405, "hello", ExternalCaller(caller_uuid), operation_key="op-ambiguous"
        )
    assert (await bridge.capabilities.read_peer_status(peer_uuid, ExternalCaller(None))).uuid == (
        peer_uuid
    )
    assert (await bridge.capabilities.read_peer_status(caller_uuid, ExternalCaller(None))).uuid == (
        caller_uuid
    )
