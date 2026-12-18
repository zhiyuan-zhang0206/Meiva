from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, suppress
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
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import PeerHTTPStatusError
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    recorded_schedule_engine,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    DirectoryFacts,
    PeerConfig,
    SignedDocument,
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
from services.agent_runner.agent_host.invocation.host_runtime.interactions.timeline_turn import (
    render_timeline_entry,
    timeline_sender_lookup,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_label import write_label
from services.agent_runner.agent_host.invocation.host_runtime.peer.host_deliver import (
    HOST_DELIVER_PATH,
    HostDeliverClient,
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
_ROWS = TypeAdapter(list[dict[str, object]])
_TOKEN = "cluster-bearer-token-host-deliver-0123456789"  # noqa: S105


class _WakeRecorder:
    def __init__(self) -> None:
        self.woken: list[UUID] = []

    def wake(self, agent: UUID) -> None:
        self.woken.append(agent)


def _setup_host(
    directory: Path, *, node_name: str = "mini", revoked: frozenset[str] = frozenset()
) -> tuple[HostLocalWrites, _WakeRecorder]:
    (directory / str(AGENT)).mkdir(parents=True, exist_ok=True)
    genesis = signed_membership(revoked=revoked)
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    waker = _WakeRecorder()
    writes = HostLocalWrites(
        HostLocalNode(directory, directory / "node.db", log, node_name, False, 2.0, Lock()),
        lambda principal, agent: (
            agent == AGENT and principal.value.startswith(("external:", "agent:"))
        ),
        waker,
    )
    writes.append_membership(genesis)
    if node_name == "mini":
        writes.activate(AGENT, (signed_origin("mini"),))
        record_local(writes.node.node_database, writes.node.local_node, AGENT)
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
) -> bytes:
    return json.dumps(
        {
            "sender_node": sender_node,
            "target_agent": target_agent,
            "sender_principal": sender_principal,
            "operation_key": operation_key,
            "kind": kind,
            "content": content,
            "payload_json": payload_json,
        }
    ).encode("utf-8")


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
            headers={"Authorization": "Bearer wrong-token", "X-Meiva-Peer-Host": "air"},
        )
        assert wrong.status_code == 401
        outsider = await probe.post(
            url,
            content=_raw_envelope(sender_node="evil"),
            headers={"Authorization": f"Bearer {_TOKEN}", "X-Meiva-Peer-Host": "evil"},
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
        assert first["delivered"] is True
        assert first["host"] == "mini"
        assert first["generation"] == 0
        assert isinstance(first["inbox_id"], int)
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
                "SELECT principal, content, payload_json FROM host_inbox WHERE id = ?",
                (first["inbox_id"],),
            ).fetchone
        )
        assert row == (f"external:{ext_uuid}", "Check build", meta)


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
        assert b"active cluster member" in body

    status, _, _ = await route.handler(_raw_envelope(sender_principal="rogue:user"))
    assert status == 403

    status, _, _ = await route.handler(_raw_envelope(target_agent=str(OTHER_AGENT)))
    assert status == 404

    origin = signed_origin("mini")
    writes.observe(AGENT, (origin, signed_handoff(origin, "air")))
    status, _, _ = await route.handler(_raw_envelope())
    assert status == 409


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
    mini_trust = mini_writes.read_membership_snapshot()
    air_trust = air_writes.read_membership_snapshot()

    mini_key = mini_home / "node.key"
    air_key = air_home / "node.key"
    _ = mini_key.write_text(KEYS["mini"].private_bytes_raw().hex())
    _ = air_key.write_text(KEYS["air"].private_bytes_raw().hex())
    mini_key.chmod(0o600)
    air_key.chmod(0o600)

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
        node_key_file=mini_key,
        cluster_token_file=mini_tok,
        endpoints={},
    )
    air_peer_cfg = PeerConfig(
        port=unused_tcp_port_factory(),
        node_key_file=air_key,
        cluster_token_file=air_tok,
        endpoints={"mini": f"http://127.0.0.1:{port}"},
    )
    stop = asyncio.Event()
    async with AsyncExitStack() as stack:
        mini_worker = await start_peer_worker(
            stack,
            mini_peer_cfg,
            mini_trust,
            mini_writes,
            mini_home,
            owner_uid=0,
            wake_outbox=lambda _a: None,
            clock=lambda: now,
        )
        air_worker = await start_peer_worker(
            stack,
            air_peer_cfg,
            air_trust,
            air_writes,
            air_home,
            owner_uid=0,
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
                operator=None,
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
            assert res["delivered"] is True
            assert res["host"] == "mini"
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
            0,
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
            0,
            OriginPrincipal(f"external:{ext_other}"),
            OperationKey("op-without-payload"),
            "chat",
            "Local ext msg",
        )
    )
    turns = HostTurnExecutor(writes, execute, lambda: datetime(2026, 12, 15, tzinfo=UTC))
    page = turns.read_page(AGENT, limit=10)
    assert len(page) == 2

    lookup = timeline_sender_lookup(
        lambda _agent: None,
        {},
        None,
        None,
        external_lookup=lambda uid: ("Local Duet", 9002) if uid == ext_other else (None, None),
    )
    by_content: dict[str, dict[str, object]] = {}
    for item in page:
        rendered = await render_timeline_entry(
            turns, AGENT, item, OriginPrincipal("operator:fixture"), None, sender_lookup=lookup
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


async def test_bridge_cross_host_direct_host_deliver_and_external_lookup(tmp_path: Path) -> None:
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
    ) -> dict[str, object]:
        delivered_calls.append(
            {
                "target_node": target_node,
                "target_agent": target_agent,
                "sender_principal": sender_principal,
                "operation_key": operation_key,
                "content": content,
                "kind": kind,
                "payload_json": payload_json,
            }
        )
        return {"delivered": True, "inbox_id": 77, "generation": 0, "host": target_node}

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
        aliases=LegacyAgentAliases("a" * 64, {405: AGENT}, {AGENT: 405}),
        turns=HostTurnExecutor(writes, execute, lambda: now),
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
    claimed = await bridge.claim_identity("antigravity-local", "Local AGY", "antigravity")
    ext_alias = claimed["alias"]
    ext_uuid = str(claimed["uuid"])
    assert isinstance(ext_alias, int)
    assert bridge.lookup_external_sender(UUID(ext_uuid)) == ("Local AGY", ext_alias)

    result = await bridge.send_message(
        499, "Direct cross-host ping", from_agent_uuid=ext_uuid, operation_key="op-direct-1"
    )
    assert result == {
        "delivered": True,
        "queued": False,
        "kind": "cluster",
        "host": "air",
        "agent_alias": None,
        "agent_uuid": str(remote_uuid),
        "inbox_id": 77,
    }
    assert len(delivered_calls) == 1
    call = delivered_calls[0]
    assert call["target_node"] == "air"
    assert call["target_agent"] == remote_uuid
    assert call["sender_principal"] == f"external:{ext_uuid}"
    assert call["operation_key"] == "op-direct-1"
    assert call["content"] == "Direct cross-host ping"
    assert call["kind"] == "chat"
    assert _OBJ.validate_json(str(call["payload_json"])) == {
        "external_sender": {"alias": ext_alias, "label": "Local AGY", "uuid": ext_uuid}
    }


async def test_bridge_configured_labels_sync_and_required_claim_label(tmp_path: Path) -> None:
    writes, _ = _setup_host(tmp_path)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    origin = signed_origin("mini")
    placement_doc = SignedDocument(
        payload=origin.signing_bytes().decode("utf-8"),
        signature=origin.signature.hex(),
    )
    cfg = AgentConfig(
        agent=AGENT,
        placement=[placement_doc],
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
        aliases=LegacyAgentAliases("a" * 64, {405: AGENT}, {AGENT: 405}),
        turns=HostTurnExecutor(writes, execute, lambda: now),
        configured_agents=(cfg,),
    )
    with pytest.raises(ValueError, match="non-empty label"):
        _ = await mini_bridge.claim_identity("bad-client", "   ", "antigravity")

    _ = await mini_bridge.claim_identity("agy-mini", "Mini AGY", "antigravity")
    with host_db_connection(mini_bridge.host_db_path, darwin=False) as conn:
        _ = conn.execute("DELETE FROM host_sync_outbox")

    mini_page = await mini_bridge.list_agents(kind="cluster", display_to_user=False)
    assert mini_page["total"] == 1
    assert mini_page["agents"] == [
        {
            "kind": "cluster",
            "alias": 405,
            "uuid": str(AGENT),
            "label": "Meiva Lead",
            "harness": "antigravity",
            "host": "mini",
            "status": "idling",
            "display_to_user": False,
        }
    ]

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

    assert await sync_air() == {"mini": 2}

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
        turns=HostTurnExecutor(writes, execute, lambda: now),
    )
    air_page = await air_bridge.list_agents()
    assert air_page["total"] == 2
    by_alias = {row["alias"]: row for row in _ROWS.validate_python(air_page["agents"])}
    assert by_alias[405]["label"] == "Meiva Lead"
    assert by_alias[405]["display_to_user"] is False
    assert by_alias[405]["harness"] == "antigravity"
    assert by_alias[1]["label"] == "Mini AGY"
    assert by_alias[1]["host"] == "mini"
    machines = await air_bridge.list_machines()
    mini_machine = next(m for m in machines if m["name"] == "mini")
    assert mini_machine["harnesses"] == ["antigravity"]
    await _relabel_reaches_both_hosts(writes, mini_bridge, air_bridge, sync_air)


async def _relabel_reaches_both_hosts(
    writes: HostLocalWrites,
    mini: HostExternalMcpBridge,
    air: HostExternalMcpBridge,
    sync_air: Callable[[], Awaitable[dict[str, int]]],
) -> None:
    """The operator relabels the Agent on its own host; the summary is republished, so
    `list_agents` on both hosts shows the new label, not the configured birth label."""
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_label(conn, "Renamed")
    mini.seed_sync_state((AGENT,))
    mini_rows = (await mini.list_agents(kind="cluster", display_to_user=False))["agents"]
    assert _ROWS.validate_python(mini_rows)[0]["label"] == "Renamed"
    assert await sync_air() == {"mini": 1}
    air_rows = _ROWS.validate_python((await air.list_agents())["agents"])
    assert {row["alias"]: row["label"] for row in air_rows}[405] == "Renamed"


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
        aliases=LegacyAgentAliases("a" * 64, {405: AGENT}, {AGENT: 405}),
        turns=HostTurnExecutor(writes, execute, lambda: now),
    )
    local_claimed = await bridge.claim_identity(
        "mini-agy", "Mini AGY", "antigravity", principal="oauth:client-mini"
    )
    assert local_claimed["alias"] == 1
    assert await bridge.resolve_principal_identity("oauth:client-mini") == str(
        local_claimed["uuid"]
    )

    peer_ext_uuid = "0190a000-0000-7000-8000-000000009099"
    with host_db_connection(bridge.host_db_path, darwin=False) as conn:
        _ = conn.execute(
            "INSERT INTO external_agents (alias, uuid, client_name, label, harness, connected_host, "
            "status, last_seen_at, created_at, metadata_json) "
            "VALUES (1, ?, 'air-agy', 'Air AGY', 'antigravity', 'air', 'online', ?, ?, '{}')",
            (peer_ext_uuid, bridge.now_iso(), bridge.now_iso()),
        )
        _ = conn.execute(
            "INSERT INTO external_agents (alias, uuid, client_name, label, harness, connected_host, "
            "status, last_seen_at, created_at, metadata_json) "
            "VALUES (405, '0190a000-0000-7000-8000-000000009405', 'clash-405', 'Ext 405', "
            "'external_mcp', 'air', 'online', ?, ?, '{}')",
            (bridge.now_iso(), bridge.now_iso()),
        )

    for bad_target in (1, 405):
        with pytest.raises(ValueError, match="UUID"):
            _ = await bridge.get_status(bad_target)
        with pytest.raises(ValueError, match="UUID"):
            _ = await bridge.send_message(bad_target, "hello", from_agent_uuid=None)

    assert (await bridge.get_status(peer_ext_uuid))["uuid"] == peer_ext_uuid
    sent_ext = await bridge.send_message(
        peer_ext_uuid, "Disambiguated ext", from_agent_uuid=None, operation_key="op-uuid-ext"
    )
    assert sent_ext["agent_uuid"] == peer_ext_uuid
    assert (await bridge.get_status(str(AGENT)))["uuid"] == str(AGENT)
