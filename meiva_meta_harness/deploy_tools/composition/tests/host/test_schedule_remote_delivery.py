"""Schedule messages take the agent message path to an agent another host runs."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.clock import SYSTEM_TIMERS
from base.daemon.http_transport import DaemonServer, start_daemon_http
from base.host.boundary.untyped import object_of
from base.host.env.processes import ProcessHomes
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    AgentHome,
    AgentMessageDelivery,
)
from meiva_meta_harness.agent_host.invocation.agent_message_wire import AgentMessagePacket
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    HostScheduleDatabases,
    HostScheduleSink,
    ScheduleLaunch,
    serve_builtin_schedules,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    NewSchedule,
    ScriptLaunch,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.fleet.agents.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    MAX_AGENT_MESSAGE_PACKET_BYTES,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from meiva_meta_harness.host.net.peer_exchange import PeerRefusedError
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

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
    writes = HostLocalWrites(
        HostLocalNode(
            path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), node, False, 2, Lock()
        ),
        lambda _principal, _target: True,
        _NoWake(),
    )
    return AgentMessageDelivery(writes, locator=directory)


def _cluster(tmp_path: Path) -> tuple[AgentMessageDelivery, AgentMessageDelivery]:
    """`mini` runs OTHER_AGENT and the node schedules; `air` runs AGENT."""
    mini = _host(tmp_path / "mini", "mini", _Directory({AGENT: AgentHome("air")}))
    air = _host(tmp_path / "air", "air")
    (tmp_path / "mini" / str(OTHER_AGENT)).mkdir()
    mini.writes.activate(OTHER_AGENT)
    record_hosted(mini.writes.node.host_db, OTHER_AGENT)
    (tmp_path / "air" / str(AGENT)).mkdir()
    air.writes.activate(AGENT)
    record_hosted(air.writes.node.host_db, AGENT)
    return mini, air


async def _engine(
    delivery: AgentMessageDelivery, work: Path, now: Callable[[], datetime] = lambda: _NOW
) -> HostScheduleEngine:
    writes = delivery.writes
    engine = HostScheduleEngine(
        HostScheduleDatabases(writes, lambda: (OTHER_AGENT,)),
        HostScheduleSink(delivery, asyncio.get_running_loop()),
        ScriptLaunch(
            interpreter=Path("python"),
            environ={},
            work_root=work / "work",
            homes=ProcessHomes(work, work, work),
            node="mini",
            sdk_socket=work / "schedule.sock",
            agent_workspace=lambda agent: work / "workspaces" / str(agent),
        ),
        now,
        timers=SYSTEM_TIMERS,
        process_control=SYSTEM_PROCESS_CONTROL,
    )
    await asyncio.to_thread(engine.recover)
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
    with AGENT_DB.read(database, timeout_s=2) as conn:
        facts = read_inbound_facts(conn, agent, after_id=0, limit=10)
    return [(fact.receipt.principal.value, fact.content) for fact in facts]


def _port(server: DaemonServer) -> int:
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
    async with server:
        url = httpx.URL(f"http://127.0.0.1:{_port(server)}")
        yield AgentMessagePeerExchange(lambda _node: url, timeout_s=2)


async def test_a_node_message_schedule_reaches_a_remote_agent_through_the_peer(
    tmp_path: Path,
) -> None:
    mini, air = _cluster(tmp_path)
    async with _peer(air) as exchange:
        engine = await _engine(replace(mini, exchange=exchange), tmp_path)
        row = await asyncio.to_thread(
            engine.create, None, _message(AGENT, "arbitrate", "machine-schedule:mini")
        )
        _ = await asyncio.to_thread(engine.tick)

    assert _inbox(air, AGENT) == [("machine-schedule:mini", "arbitrate")]
    assert engine.read(None, row.id).last_error is None


async def test_a_node_script_send_reaches_a_remote_agent_once_per_operation_key(
    tmp_path: Path,
) -> None:
    mini, air = _cluster(tmp_path)
    async with _peer(air) as exchange:
        sink = HostScheduleSink(replace(mini, exchange=exchange), asyncio.get_running_loop())
        # What the host SDK hands the sink for one `send_message` of a script run.
        for _ in range(2):
            await asyncio.to_thread(
                sink.from_node, AGENT, "schedule-sdk:" + "a" * 64, "tab guard tripped"
            )

    assert _inbox(air, AGENT) == [("machine-schedule:mini", "tab guard tripped")]


async def test_a_node_message_to_a_local_agent_is_accepted_here(tmp_path: Path) -> None:
    mini, _air = _cluster(tmp_path)
    sink = HostScheduleSink(mini, asyncio.get_running_loop())

    # A local target takes no peer exchange: this delivery has none.
    await asyncio.to_thread(
        sink.from_node, OTHER_AGENT, "schedule:node:1:2026-12-18T12:00:00+00:00", "local tick"
    )

    assert _inbox(mini, OTHER_AGENT) == [("machine-schedule:mini", "local tick")]


async def test_an_agent_schedule_wakes_a_remote_agent(tmp_path: Path) -> None:
    mini, air = _cluster(tmp_path)
    async with _peer(air) as exchange:
        engine = await _engine(replace(mini, exchange=exchange), tmp_path)
        row = await asyncio.to_thread(
            engine.create, OTHER_AGENT, _message(AGENT, "wake up", f"agent:{OTHER_AGENT}")
        )
        _ = await asyncio.to_thread(engine.tick)

    assert _inbox(air, AGENT) == [(f"agent:{OTHER_AGENT}", "wake up")]
    assert engine.read(OTHER_AGENT, row.id).last_error is None


async def test_a_recurring_fire_to_an_unreachable_machine_is_recorded_and_not_sent_later(
    tmp_path: Path,
) -> None:
    mini, air = _cluster(tmp_path)
    engine = await _engine(mini, tmp_path)  # no connection to any peer
    row = await asyncio.to_thread(
        engine.create, None, _message(AGENT, "arbitrate", "machine-schedule:mini")
    )

    _ = await asyncio.to_thread(engine.tick)

    failed = await asyncio.to_thread(engine.read, None, row.id)
    assert failed.last_error is not None and "machine air" in failed.last_error
    assert failed.next_fire_at is not None and failed.next_fire_at > _NOW
    assert _inbox(air, AGENT) == []


async def test_the_built_in_schedules_are_read_while_a_fire_waits_for_the_event_loop(
    tmp_path: Path,
) -> None:
    mini, _air = _cluster(tmp_path)
    asked, answer = asyncio.Event(), asyncio.Event()

    async def slow_machine(_request: httpx.Request) -> httpx.Response:
        asked.set()
        _ = await answer.wait()
        return httpx.Response(503)

    exchange = AgentMessagePeerExchange(
        lambda _node: httpx.URL("http://air.test"), transport=httpx.MockTransport(slow_machine)
    )
    engine = await _engine(replace(mini, exchange=exchange), tmp_path)
    message = _message(AGENT, "arbitrate", "machine-schedule:mini")
    _ = await asyncio.to_thread(engine.create, None, message)
    launch = ScheduleLaunch(
        interpreter=Path("python"),
        environ={},
        source_root=Path(__file__).parents[5],
        homes=ProcessHomes(tmp_path, tmp_path, tmp_path),
        node="mini",
    )

    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        # The fire holds the engine's lock until this loop has delivered its message.
        _ = tasks.create_task(asyncio.to_thread(engine.tick))
        _ = await asked.wait()
        builtins = tasks.create_task(
            serve_builtin_schedules(launch, mini.writes, engine, timezone="UTC", now=lambda: _NOW)
        )
        await asyncio.sleep(0.1)
        assert not builtins.done()
        answer.set()

    rows, _ = engine.snapshot(None)
    assert "memory-sync" in {row.name for row in rows}


async def test_a_one_shot_to_an_unreachable_machine_arrives_once_it_is_back(tmp_path: Path) -> None:
    mini, air = _cluster(tmp_path)
    once = ScheduleTrigger(kind="at", timezone="UTC", run_at=_NOW)
    new = replace(_message(AGENT, "remind", f"agent:{OTHER_AGENT}"), trigger=once)
    cut_off = await _engine(mini, tmp_path)  # no connection to any peer
    row = await asyncio.to_thread(cut_off.create, OTHER_AGENT, new)
    _ = await asyncio.to_thread(cut_off.tick)
    waiting = await asyncio.to_thread(cut_off.read, OTHER_AGENT, row.id)
    assert waiting.enabled and "machine air" in (waiting.last_error or "")

    async with _peer(air) as exchange:
        back = await _engine(
            replace(mini, exchange=exchange), tmp_path, lambda: _NOW + timedelta(seconds=30)
        )
        _ = await asyncio.to_thread(back.tick)

    assert _inbox(air, AGENT) == [(f"agent:{OTHER_AGENT}", "remind")]
    assert not back.read(OTHER_AGENT, row.id).enabled


@pytest.mark.parametrize(("status", "tried_again"), [(503, True), (422, False), (403, False)])
async def test_a_peer_refusal_ends_a_one_shot_unless_the_host_is_unavailable(
    tmp_path: Path, status: int, tried_again: bool
) -> None:
    mini, _air = _cluster(tmp_path)

    async def refuse(_packet: AgentMessagePacket) -> AgentMessagePacket:
        raise PeerRefusedError(status)

    engine = await _engine(replace(mini, exchange=refuse), tmp_path)
    once = ScheduleTrigger(kind="at", timezone="UTC", run_at=_NOW)
    new = replace(_message(AGENT, "remind", f"agent:{OTHER_AGENT}"), trigger=once)
    row = await asyncio.to_thread(engine.create, OTHER_AGENT, new)
    _ = await asyncio.to_thread(engine.tick)

    assert engine.read(OTHER_AGENT, row.id).enabled is tried_again
    told = [content for _, content in _inbox(mini, OTHER_AGENT)]
    assert len(told) == (0 if tried_again else 1)


@pytest.mark.parametrize("status", [500, 502, 504])
async def test_a_one_shot_whose_receipt_was_lost_to_a_5xx_arrives_once(
    tmp_path: Path, status: int
) -> None:
    mini, air = _cluster(tmp_path)
    clock = _NOW
    received = agent_message_peer_route(air)
    answers: list[int] = []

    async def reply(request: httpx.Request) -> httpx.Response:
        code, body, content_type = await received(request.content)
        answers.append(code)
        if len(answers) == 1:
            return httpx.Response(status, content=b"possible delivery")
        return httpx.Response(code, content=body, headers={"content-type": content_type})

    exchange = AgentMessagePeerExchange(
        lambda _node: httpx.URL("http://127.0.0.1:8080"), transport=httpx.MockTransport(reply)
    )
    engine = await _engine(replace(mini, exchange=exchange), tmp_path, lambda: clock)
    once = ScheduleTrigger(kind="at", timezone="UTC", run_at=_NOW)
    new = replace(_message(AGENT, "remind", f"agent:{OTHER_AGENT}"), trigger=once)
    row = await asyncio.to_thread(engine.create, OTHER_AGENT, new)
    _ = await asyncio.to_thread(engine.tick)
    assert engine.read(OTHER_AGENT, row.id).enabled

    clock = _NOW + timedelta(seconds=30)
    _ = await asyncio.to_thread(engine.tick)
    assert answers == [200, 200]
    assert not engine.read(OTHER_AGENT, row.id).enabled
    assert _inbox(air, AGENT) == [(f"agent:{OTHER_AGENT}", "remind")]
