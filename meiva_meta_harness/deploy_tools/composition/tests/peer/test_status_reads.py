from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.api_contracts.external_bridge.wire import BridgeBinding, BridgeEvent, BridgeStatus
from base.api_contracts.harness.values import AgentRunStatus, AttachedRunStatus
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from meiva.support.host_sdk import AgentStatusRead, ReadAgentStatus
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
    PeerMessageExchange,
)
from meiva_meta_harness.agent_host.invocation.agent_message_wire import AgentMessagePacket
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_hosts,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.peer import (
    PeerStatusSnapshot,
    read_peer_liveness,
    read_peer_status,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import host_db_connection
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.mcp_subscriptions import (
    read_last_contact,
    record_agent_contact,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    append_events,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.fleet.agents.agent_call_wire import AGENT_CALL
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls
from meiva_meta_harness.fleet.agents.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError


class _AirHostsTarget:
    async def locate(self, agent: UUID) -> AgentHome | None:
        return AgentHome("air") if agent == OTHER_AGENT else None

    def forget(self, agent: UUID) -> None:
        del agent

    async def refresh(self) -> set[str]:
        return set()


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == OTHER_AGENT


def _node(path: Path, name: str, target_host: str) -> HostLocalWrites:
    path.mkdir()
    writes = HostLocalWrites(
        HostLocalNode(
            path,
            path / "host.db",
            CLUSTER,
            frozenset({"mini", "air", "laptop-air"}),
            name,
            False,
            2,
            Lock(),
        ),
        lambda caller, agent: caller.value == f"agent:{AGENT}" and agent == OTHER_AGENT,
        _Wake(),
    )
    for agent, host in ((AGENT, "mini"), (OTHER_AGENT, target_host)):
        (path / str(agent)).mkdir()
        if host == name:
            writes.activate(agent)
        record_hosts(path / "host.db", name, (agent, host))
    return writes


def _now() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def _nonce_factory() -> Callable[[], str]:
    sequence = count()
    return lambda: f"operation-{next(sequence)}"


def _learns_no_number(agent: UUID, number: int) -> None:
    raise AssertionError(f"unexpected Agent number {number} for {agent}")


async def _no_attached_status(_agent: UUID, _authorize: HostScopeCheck) -> AttachedRunStatus | None:
    return None


def require_claim(_conn: object) -> None:
    return None


@asynccontextmanager
async def _wire(
    host: HostLocalWrites,
    turns: RecordedTurns,
    *,
    read_attached_status: Callable[
        [UUID, HostScopeCheck], Awaitable[AttachedRunStatus | None]
    ] = _no_attached_status,
    last_contact: Callable[[UUID], datetime | None] | None = None,
    http_timeout: float = 3.0,
) -> AsyncGenerator[tuple[PeerMessageExchange, asyncio.Server]]:
    receiver = AgentMessageDelivery(host)
    service = AgentPeerCalls(
        host,
        turns,
        _nonce_factory(),
        receiver,
        projection=ProjectionReader(host, now=_now),
        learn_number=_learns_no_number,
        read_attached_status=read_attached_status,
        last_contact=last_contact,
    )
    route = ("POST", AGENT_MESSAGE_PEER_PATH)
    server = await start_daemon_http(
        host="127.0.0.1",
        port=0,
        health_response=lambda: (200, b"{}"),
        extra_routes={
            route: agent_message_peer_route(receiver, agent_call=(AGENT_CALL, service.receive))
        },
    )
    address = object_of(server.sockets[0].getsockname)
    match address:
        case (str() as bound, int() as port):
            url = httpx.URL(f"http://{bound}:{port}")
        case _:
            raise AssertionError("fixture server did not bind IPv4")
    async with server, httpx.AsyncClient(timeout=http_timeout, trust_env=False) as http:
        transmission = AgentMessagePeerExchange(http, lambda _node: url)
        yield transmission, server


@pytest.mark.parametrize(
    ("attached", "expected"),
    [("idle", "idling"), ("running", "running"), ("unavailable", "unavailable")],
)
async def test_peer_status_read_uses_injected_attached_status(
    tmp_path: Path, attached: AttachedRunStatus, expected: AgentRunStatus
) -> None:
    ingress = _node(tmp_path / "source", "mini", "air")
    host = _node(tmp_path / "target", "air", "air")

    async def read_attached_status(
        agent: UUID, _authorize: HostScopeCheck
    ) -> AttachedRunStatus | None:
        assert agent == OTHER_AGENT
        return attached

    async with _wire(
        host,
        RecordedTurns(),
        read_attached_status=read_attached_status,
    ) as (exchange, _server):
        calls = AgentPeerCalls(
            ingress,
            RecordedTurns(),
            _nonce_factory(),
            AgentMessageDelivery(ingress, locator=_AirHostsTarget()),
            exchange,
            projection=ProjectionReader(ingress, now=_now),
            learn_number=_learns_no_number,
            read_attached_status=_no_attached_status,
        )
        result = await calls.call(AGENT, OTHER_AGENT, ReadAgentStatus(target=42), require_claim)
    expected_working = expected == "running"
    expected_liveness = (
        "unavailable" if expected == "unavailable" else ("working" if expected_working else "idle")
    )
    assert result == AgentStatusRead(
        status=expected,
        working=expected_working,
        active=expected_working,
        liveness=expected_liveness,
    )


@pytest.mark.parametrize("has_projection", [False, True])
async def test_peer_status_reads_durable_bridge_projection(
    tmp_path: Path,
    has_projection: bool,
) -> None:
    ingress = _node(tmp_path / "source", "mini", "air")
    host = _node(tmp_path / "target", "air", "air")
    binding = BridgeBinding(
        agent_uuid=OTHER_AGENT,
        binding_id="a" * 32,
        generation=1,
        provider="antigravity",
        native_session_id="fixture-cascade",
    )
    _stage_attached_home(host, binding, has_projection=has_projection)
    reader = AttachedRunStatusReader(host, lambda _agent: binding)
    async with _wire(
        host,
        RecordedTurns(),
        read_attached_status=reader.read_if_attached,
    ) as (exchange, _server):
        calls = AgentPeerCalls(
            ingress,
            RecordedTurns(),
            _nonce_factory(),
            AgentMessageDelivery(ingress, locator=_AirHostsTarget()),
            exchange,
            projection=ProjectionReader(ingress, now=_now),
            learn_number=_learns_no_number,
            read_attached_status=_no_attached_status,
        )
        result = await calls.call(AGENT, OTHER_AGENT, ReadAgentStatus(target=42), require_claim)
    assert result == AgentStatusRead(
        status="running" if has_projection else "unavailable",
        working=has_projection,
        active=has_projection,
        liveness="working" if has_projection else "unavailable",
    )


async def test_peer_status_carries_a_cloud_agents_last_contact(tmp_path: Path) -> None:
    ingress = _node(tmp_path / "source", "mini", "air")
    host = _node(tmp_path / "target", "air", "air")
    with host.local_turn_transaction(OTHER_AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")
    with host_db_connection(host.node.host_db) as conn:
        record_agent_contact(conn, str(OTHER_AGENT), _now().isoformat())
    async with _wire(
        host,
        RecordedTurns(),
        read_attached_status=AttachedRunStatusReader(host, lambda _agent: None).read_if_attached,
        last_contact=partial(read_last_contact, host.node.host_db),
    ) as (exchange, _server):
        calls = AgentPeerCalls(
            ingress,
            RecordedTurns(),
            _nonce_factory(),
            AgentMessageDelivery(ingress, locator=_AirHostsTarget()),
            exchange,
            projection=ProjectionReader(ingress, now=_now),
            learn_number=_learns_no_number,
            read_attached_status=_no_attached_status,
        )
        snapshot = await read_peer_liveness(
            cluster_uuid=OTHER_AGENT,
            host_node="air",
            local_node="mini",
            read_running=_unexpected_running,
            agent_calls=calls,
            source=AGENT,
            authorize_source=require_claim,
        )
    assert snapshot == PeerStatusSnapshot(
        "unavailable", working=False, active=False, liveness="unavailable", last_seen_at=_now()
    )


def _stage_attached_home(
    writes: HostLocalWrites,
    binding: BridgeBinding,
    *,
    has_projection: bool,
) -> None:
    with writes.local_turn_transaction(binding.agent_uuid, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
        if has_projection:
            append_events(
                conn,
                binding,
                [
                    BridgeEvent(
                        binding_id=binding.binding_id,
                        generation=binding.generation,
                        event_id="running",
                        seq=1,
                        payload=BridgeStatus(status="running"),
                    )
                ],
            )


def _unexpected_running(_agent: UUID) -> str | None:
    raise AssertionError("a remote status read must not inspect local turns")


async def test_read_peer_status_without_agent_calls_returns_unavailable() -> None:
    assert (
        await read_peer_status(
            cluster_uuid=OTHER_AGENT,
            host_node="air",
            local_node="mini",
            read_running=_unexpected_running,
            agent_calls=None,
        )
        == "unavailable"
    )


@pytest.mark.parametrize(
    "failure",
    [PeerHTTPStatusError(422), ConnectionError("peer exchange failed")],
)
async def test_read_peer_status_maps_failed_remote_status_to_unavailable(
    tmp_path: Path, failure: Exception
) -> None:
    ingress = _node(tmp_path / "source", "mini", "air")

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        del packet
        raise failure

    calls = AgentPeerCalls(
        ingress,
        RecordedTurns(),
        _nonce_factory(),
        AgentMessageDelivery(ingress, locator=_AirHostsTarget()),
        exchange,
        projection=ProjectionReader(ingress, now=_now),
        learn_number=_learns_no_number,
        read_attached_status=_no_attached_status,
    )
    assert (
        await read_peer_status(
            cluster_uuid=OTHER_AGENT,
            host_node="air",
            local_node="mini",
            read_running=_unexpected_running,
            agent_calls=calls,
        )
        == "unavailable"
    )
