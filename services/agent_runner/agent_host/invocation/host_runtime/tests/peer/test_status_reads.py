from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.agents.incarnation.host_sdk import AgentStatusRead, ReadAgentStatus
from base.api_contracts.live_chat import AgentRunStatus, AttachedRunStatus
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind, PlacementLink
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_link,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_hosts
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import PeerHTTPStatusError
from base.lm.harness.antigravity.rpc import AntigravityServer
from base.paths import repo_root
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
    PeerMessageExchange,
)
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.agent_message_wire import AgentMessagePacket
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AgyProviderStatus,
    AttachedRunStatusReader,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.external_mcp_ops import (
    cluster_get_status,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_call_wire import AGENT_CALL
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_calls import AgentPeerCalls
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostScopeCheck,
    HostTurnInput,
    HostTurnResult,
)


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


def _node(path: Path, name: str, source: PlacementLink, target: PlacementLink) -> HostLocalWrites:
    path.mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    writes = HostLocalWrites(
        HostLocalNode(path, path / "host.db", log, name, False, 2, Lock()),
        lambda caller, agent: caller.value == f"agent:{AGENT}" and agent == OTHER_AGENT,
        _Wake(),
    )
    writes.append_membership(genesis)
    for placement in (source, target):
        (path / str(placement.agent)).mkdir()
        change = writes.activate if placement.host_node == name else writes.observe
        change(placement.agent, (placement,))
    record_hosts(path / "host.db", name, source, target)
    return writes


def _now() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def _nonce_factory() -> Callable[[], str]:
    sequence = count()
    return lambda: f"operation-{next(sequence)}"


async def _unexpected(_turn: HostTurnInput) -> HostTurnResult:
    raise AssertionError("the source must not execute a target turn")


async def _no_attached_status(_agent: UUID, _authorize: HostScopeCheck) -> AttachedRunStatus | None:
    return None


def require_claim(_conn: object) -> None:
    return None


@asynccontextmanager
async def _wire(
    host: HostLocalWrites,
    turns: HostTurnExecutor,
    *,
    read_attached_status: Callable[
        [UUID, HostScopeCheck], Awaitable[AttachedRunStatus | None]
    ] = _no_attached_status,
    http_timeout: float = 3.0,
) -> AsyncGenerator[tuple[PeerMessageExchange, asyncio.Server]]:
    receiver = AgentMessageDelivery(host)
    service = AgentPeerCalls(
        host,
        turns,
        _nonce_factory(),
        receiver,
        read_attached_status=read_attached_status,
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


def _bind_attached(writes: HostLocalWrites, agent: UUID, cascade: str) -> None:
    ddl = (
        (repo_root() / "db" / "schema.sql")
        .read_text(encoding="utf-8")
        .split("-- Host-level webhook subscriptions")[0]
    )
    with writes.local_turn_transaction(agent, write=True) as (conn, _):
        for statement in ddl.split(";"):
            if statement.strip():
                _ = conn.execute(statement)
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            ("a" * 32, b"v" * 32, cascade, "/fixture/transcript_full.jsonl"),
        )


@pytest.mark.parametrize(
    ("attached", "expected"),
    [("idle", "idling"), ("running", "running"), ("unavailable", "unavailable")],
)
async def test_peer_status_read_uses_injected_attached_status(
    tmp_path: Path, attached: AttachedRunStatus, expected: AgentRunStatus
) -> None:
    source = signed_origin("mini")
    target = signed_link(
        index=0,
        host="air",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer="operator",
        agent=OTHER_AGENT,
    )
    ingress = _node(tmp_path / "source", "mini", source, target)
    host = _node(tmp_path / "target", "air", source, target)

    async def read_attached_status(
        agent: UUID, _authorize: HostScopeCheck
    ) -> AttachedRunStatus | None:
        assert agent == OTHER_AGENT
        return attached

    async with _wire(
        host,
        HostTurnExecutor(host, _unexpected, _now),
        read_attached_status=read_attached_status,
    ) as (exchange, _server):
        calls = AgentPeerCalls(
            ingress,
            HostTurnExecutor(ingress, _unexpected, _now),
            _nonce_factory(),
            AgentMessageDelivery(ingress, locator=_AirHostsTarget()),
            exchange,
            read_attached_status=_no_attached_status,
        )
        result = await calls.call(AGENT, OTHER_AGENT, ReadAgentStatus(target=42), require_claim)
    assert result == AgentStatusRead(status=expected)


async def test_peer_status_read_stalls_provider_and_returns_unavailable(
    tmp_path: Path,
) -> None:
    source = signed_origin("mini")
    target = signed_link(
        index=0,
        host="air",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer="operator",
        agent=OTHER_AGENT,
    )
    ingress = _node(tmp_path / "source", "mini", source, target)
    host = _node(tmp_path / "target", "air", source, target)
    _bind_attached(host, OTHER_AGENT, "fixture-cascade")

    async def stalled(request: httpx.Request) -> httpx.Response:
        del request
        await asyncio.sleep(30)
        return httpx.Response(200, content=b"{}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(stalled)) as provider_http:
        provider = AgyProviderStatus(
            home_dir=tmp_path,
            environ={},
            server=AntigravityServer("127.0.0.1:1", "fixture-ticket"),
            http_client=provider_http,
        )
        reader = AttachedRunStatusReader(host, provider)
        async with _wire(
            host,
            HostTurnExecutor(host, _unexpected, _now),
            read_attached_status=reader.read_if_attached,
            http_timeout=5.0,
        ) as (exchange, _server):
            calls = AgentPeerCalls(
                ingress,
                HostTurnExecutor(ingress, _unexpected, _now),
                _nonce_factory(),
                AgentMessageDelivery(ingress, locator=_AirHostsTarget()),
                exchange,
                read_attached_status=_no_attached_status,
            )
            started = asyncio.get_running_loop().time()
            result = await calls.call(AGENT, OTHER_AGENT, ReadAgentStatus(target=42), require_claim)
            elapsed = asyncio.get_running_loop().time() - started
    assert result == AgentStatusRead(status="unavailable")
    assert elapsed < 5.0


def _unexpected_running(_agent: UUID) -> int | None:
    raise AssertionError("a remote status read must not inspect local turns")


async def test_cluster_get_status_without_agent_calls_returns_unavailable() -> None:
    assert (
        await cluster_get_status(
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
async def test_cluster_get_status_maps_failed_remote_status_to_unavailable(
    tmp_path: Path, failure: Exception
) -> None:
    source = signed_origin("mini")
    target = signed_link(
        index=0,
        host="air",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer="operator",
        agent=OTHER_AGENT,
    )
    ingress = _node(tmp_path / "source", "mini", source, target)

    async def exchange(packet: AgentMessagePacket) -> AgentMessagePacket:
        del packet
        raise failure

    calls = AgentPeerCalls(
        ingress,
        HostTurnExecutor(ingress, _unexpected, _now),
        _nonce_factory(),
        AgentMessageDelivery(ingress, locator=_AirHostsTarget()),
        exchange,
        read_attached_status=_no_attached_status,
    )
    assert (
        await cluster_get_status(
            cluster_uuid=OTHER_AGENT,
            host_node="air",
            local_node="mini",
            read_running=_unexpected_running,
            agent_calls=calls,
        )
        == "unavailable"
    )
