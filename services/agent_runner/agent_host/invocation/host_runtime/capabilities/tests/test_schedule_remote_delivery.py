"""Schedule messages take the agent message path to an agent another host runs."""

from asyncio import Server
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx

from base.agents.inbox.host_write import OperationKey
from base.agents.inbox.sqlite_store import read_inbound_facts
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_link,
    signed_membership,
    signed_origin,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, body_digest
from base.cluster.authority.tests.hosting_fixture import record_local
from base.daemon.http_transport import start_daemon_http
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    NODE_OUTBOX,
    AgentHome,
    AgentMessageDelivery,
)
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
    unconfigured_exchange,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    HostScheduleDatabases,
    HostScheduleSink,
)
from services.agent_runner.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    NewSchedule,
    ScriptLaunch,
)
from services.agent_runner.agent_host.invocation.host_schedules.plan import ScheduleTrigger

_NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
_HOURLY = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=3600)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


@dataclass
class _Directory:
    homes: dict[UUID, AgentHome]

    async def locate(self, agent: UUID) -> AgentHome | None:
        return self.homes.get(agent)

    def forget(self, agent: UUID) -> None:
        del agent

    async def refresh(self) -> set[str]:
        return set()


def _host(path: Path, node: str, directory: _Directory | None = None) -> AgentMessageDelivery:
    path.mkdir()
    genesis = signed_membership()
    log = MembershipLog(CLUSTER, public_key(KEYS[OPERATOR]), body_digest(genesis.signing_bytes()))
    writes = HostLocalWrites(
        HostLocalNode(path, path / "node.db", log, node, False, 2, Lock()),
        lambda _principal, _target: True,
        _NoWake(),
    )
    writes.append_membership(genesis)
    return AgentMessageDelivery(writes, locator=directory)


def _cluster(tmp_path: Path) -> tuple[AgentMessageDelivery, AgentMessageDelivery]:
    """`mini` runs OTHER_AGENT and the node schedules; `air` runs AGENT."""
    mini = _host(tmp_path / "mini", "mini", _Directory({AGENT: AgentHome("air", 0)}))
    air = _host(tmp_path / "air", "air")
    origin = signed_link(
        index=0,
        host="mini",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT,
    )
    (tmp_path / "mini" / str(OTHER_AGENT)).mkdir()
    mini.writes.activate(OTHER_AGENT, (origin,))
    record_local(mini.writes.node.node_database, mini.writes.node.local_node, OTHER_AGENT)
    (tmp_path / "air" / str(AGENT)).mkdir()
    air.writes.activate(AGENT, (signed_origin("air"),))
    record_local(air.writes.node.node_database, air.writes.node.local_node, AGENT)
    return mini, air


def _engine(delivery: AgentMessageDelivery, work: Path) -> HostScheduleEngine:
    writes = delivery.writes
    engine = HostScheduleEngine(
        HostScheduleDatabases(writes, lambda: (OTHER_AGENT,)),
        HostScheduleSink(writes, delivery),
        ScriptLaunch(Path("python"), work, {}, work / "node-schedules"),
        lambda: _NOW,
    )
    engine.recover()
    return engine


def _message(target: UUID, content: str, created_by: str) -> NewSchedule:
    return NewSchedule(
        name=content,
        description=None,
        trigger=_HOURLY,
        action="message",
        timeout_seconds=60,
        next_fire_at=_NOW,
        created_by=created_by,
        target_agent_uuid=str(target),
        message=content,
    )


def _inbox(delivery: AgentMessageDelivery, agent: UUID) -> list[tuple[str, str]]:
    database = delivery.writes.node.agent_state_dir / str(agent) / "agent.db"
    with read_transaction(database, timeout_s=2) as conn:
        facts = read_inbound_facts(conn, agent, after_id=0, limit=10)
    return [(fact.receipt.principal.value, fact.content) for fact in facts]


def _port(server: Server) -> int:
    match object_of(server.sockets[0].getsockname):
        case (str(), int() as port):
            return port
        case _:
            raise ValueError("not a loopback IPv4 address")


@asynccontextmanager
async def _peer(delivery: AgentMessageDelivery) -> AsyncGenerator[AgentMessagePeerExchange]:
    route = ("POST", AGENT_MESSAGE_PEER_PATH)
    server = await start_daemon_http(
        host="127.0.0.1",
        port=0,
        health_response=lambda: (200, b"{}"),
        extra_routes={route: agent_message_peer_route(delivery)},
        body_limits={route: MAX_AGENT_MESSAGE_PACKET_BYTES},
    )
    async with server, httpx.AsyncClient(timeout=2, trust_env=False) as client:
        url = httpx.URL(f"http://127.0.0.1:{_port(server)}")
        yield AgentMessagePeerExchange(client, lambda _node: url)


async def test_a_node_message_schedule_reaches_a_remote_agent_through_the_peer(
    tmp_path: Path,
) -> None:
    mini, air = _cluster(tmp_path)
    engine = _engine(mini, tmp_path)
    row = engine.create(None, _message(AGENT, "arbitrate", "machine-schedule:mini"))

    _ = engine.tick()
    assert mini.pending(None) == ((AGENT, 1, None),)
    async with _peer(air) as exchange:
        assert await mini.dispatch_pending(NODE_OUTBOX, exchange) == 1
        assert await mini.dispatch_pending(NODE_OUTBOX, exchange) == 0
    assert mini.pending(None) == ()

    assert _inbox(air, AGENT) == [("machine-schedule:mini", "arbitrate")]
    assert engine.read(None, row.id).last_error is None


async def test_a_node_script_send_reaches_a_remote_agent_once_per_operation_key(
    tmp_path: Path,
) -> None:
    mini, air = _cluster(tmp_path)
    sink = HostScheduleSink(mini.writes, mini)

    # What the host SDK hands the sink for one `send_message` of a script run.
    sink.from_node(AGENT, "schedule-sdk:" + "a" * 64, "tab guard tripped")
    sink.from_node(AGENT, "schedule-sdk:" + "a" * 64, "tab guard tripped")
    async with _peer(air) as exchange:
        assert await mini.dispatch_pending(NODE_OUTBOX, exchange) == 1

    assert _inbox(air, AGENT) == [("machine-schedule:mini", "tab guard tripped")]
    receipt = mini.enqueue_from_node(
        AGENT, OperationKey("schedule-sdk:" + "a" * 64), "tab guard tripped"
    ).receipt
    assert receipt is not None and receipt.principal.value == "machine-schedule:mini"


async def test_a_node_message_to_a_local_agent_is_accepted_here(tmp_path: Path) -> None:
    mini, _air = _cluster(tmp_path)
    sink = HostScheduleSink(mini.writes, mini)

    sink.from_node(OTHER_AGENT, "schedule:node:1:2026-12-18T12:00:00+00:00", "local tick")

    # A local target is accepted in process; this exchange would refuse any peer send.
    assert await mini.dispatch_pending(NODE_OUTBOX, unconfigured_exchange) == 1
    assert _inbox(mini, OTHER_AGENT) == [("machine-schedule:mini", "local tick")]


async def test_an_agent_schedule_wakes_a_remote_agent_through_its_outbox(tmp_path: Path) -> None:
    mini, air = _cluster(tmp_path)
    engine = _engine(mini, tmp_path)
    row = engine.create(OTHER_AGENT, _message(AGENT, "wake up", f"agent:{OTHER_AGENT}"))

    _ = engine.tick()
    assert mini.pending(OTHER_AGENT) == ((AGENT, 1, None),)
    async with _peer(air) as exchange:
        assert await mini.dispatch_pending(OTHER_AGENT, exchange) == 1
    assert mini.pending(OTHER_AGENT) == ()

    assert _inbox(air, AGENT) == [(f"agent:{OTHER_AGENT}", "wake up")]
    assert engine.read(OTHER_AGENT, row.id).last_error is None
