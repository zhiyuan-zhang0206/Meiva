"""The sessions of a harness that stay open past the idle limit, over the lanes of several Agents."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from itertools import count
from pathlib import Path
from uuid import UUID

from base.api_contracts.harness.arp.events import ArpEvent, TurnFaulted, TurnStarted
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import BackgroundWork
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from mmhr.agent_host.invocation.external.resident_policy import ResidentPolicy
from mmhr.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.tests.host_fixture import fixture_host
from mmhr.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    FixtureSession,
    FixtureSessionDriver,
)
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from mmhr.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT

THIRD_AGENT = UUID("0190a000-0000-7000-8000-000000000003")
AGENTS = (AGENT, OTHER_AGENT, THIRD_AGENT)
AGY, CODEX = Harness.ANTIGRAVITY, Harness.CODEX
# Well below the 60 seconds after which a lane looks again on its own.
PROMPT_S = 5
IDLE_S = 0.05


class _Session(FixtureSession):
    def __init__(self, harness: Harness, *, works: bool = False) -> None:
        super().__init__()
        self.harness: str = harness
        self.works = works
        self.looks = 0

    def background_work(self) -> BackgroundWork:
        self.looks += 1
        return BackgroundWork(unverified=self.works)


class _Driver(FixtureSessionDriver):
    def __init__(self, sessions: dict[UUID, _Session]) -> None:
        super().__init__(sessions[AGENT])
        self.sessions = sessions

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        del first
        return self.sessions[agent]

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        del session
        if isinstance(event, TurnStarted):
            self.sessions[agent].started.put_nowait(event.turn_id)
        return False


class _Fleet:
    """The lanes of one Host; an Agent's session opens with its first turn."""

    def __init__(self, service: DeliveryService, sessions: dict[UUID, _Session]) -> None:
        self.service = service
        self.sessions = sessions

    async def begin_turn(self, agent: UUID) -> str:
        await self.service.queue_compact(agent, "open-the-session")
        return await asyncio.wait_for(self.sessions[agent].started.get(), PROMPT_S)

    async def run_turn(self, agent: UUID) -> None:
        turn = await self.begin_turn(agent)
        self.sessions[agent].output.put_nowait(TurnFaulted(turn, "done"))
        await _until(lambda: not self.service.busy(agent))

    def open(self) -> set[UUID]:
        return {agent for agent, session in self.sessions.items() if not session.closed}


async def _until(reached: Callable[[], bool]) -> None:
    async with asyncio.timeout(PROMPT_S):
        while not reached():
            await asyncio.sleep(0.01)


def _hosting(directory: Path) -> HostLocalWrites:
    writes = fixture_host(directory)
    for agent in AGENTS[1:]:
        (directory / str(agent)).mkdir()
        writes.activate(agent)
    record_hosted(writes.node.host_db, *AGENTS[1:])
    return writes


@asynccontextmanager
async def _fleet(
    directory: Path, keep: dict[Harness, int], *sessions: _Session
) -> AsyncGenerator[_Fleet]:
    opened = dict(zip(AGENTS, sessions, strict=False))
    selections = count()
    service = DeliveryService(
        _hosting(directory),
        system_clock(),
        _Driver(opened),
        mint_selection=lambda: f"selection-{next(selections)}",
        policy=ResidentPolicy(idle_ttl_seconds=IDLE_S, keep_open=keep),
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as lanes:
        for agent in opened:
            _ = lanes.create_task(service.run_inbox(agent, asyncio.Event(), stop))
        try:
            yield _Fleet(service, opened)
        finally:
            stop.set()
            service.wake_all()


def _closed(records: LogRecords) -> list[str]:
    return [str(record["message"]) for record in records.events("harness_session_closed")]


def _for_idling(agent: UUID) -> str:
    return f"Closed the harness session of agent {agent}: idle session"


async def test_a_kept_session_outlives_the_idle_limit_without_a_busy_lane(tmp_path: Path) -> None:
    session = _Session(AGY)
    async with _fleet(tmp_path, {AGY: 1}, session) as fleet:
        await fleet.run_turn(AGENT)
        await asyncio.sleep(IDLE_S * 2)
        looks = session.looks
        assert looks > 0
        await asyncio.sleep(IDLE_S * 6)
        assert session.looks == looks
        assert fleet.open() == {AGENT}


async def test_one_session_more_than_kept_closes_the_longest_unused_at_once(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    async with _fleet(tmp_path, {AGY: 2}, *(_Session(AGY) for _ in AGENTS)) as fleet:
        await fleet.run_turn(OTHER_AGENT)
        await fleet.run_turn(AGENT)
        await asyncio.sleep(IDLE_S * 2)
        assert _closed(loguru_records) == []
        _ = await fleet.begin_turn(THIRD_AGENT)
        await _until(lambda: bool(_closed(loguru_records)))
        await asyncio.sleep(IDLE_S * 2)
        assert _closed(loguru_records) == [_for_idling(OTHER_AGENT)]
        assert fleet.open() == {AGENT, THIRD_AGENT}


async def test_a_session_with_background_work_is_not_closed_to_make_room(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    async with _fleet(tmp_path, {AGY: 1}, _Session(AGY, works=True), _Session(AGY)) as fleet:
        await fleet.run_turn(AGENT)
        await fleet.run_turn(OTHER_AGENT)
        await _until(lambda: bool(_closed(loguru_records)))
        assert _closed(loguru_records) == [_for_idling(OTHER_AGENT)]
        assert fleet.open() == {AGENT}


async def test_a_session_of_another_harness_takes_no_place(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    async with _fleet(tmp_path, {AGY: 1}, _Session(AGY), _Session(CODEX)) as fleet:
        await fleet.run_turn(AGENT)
        await fleet.run_turn(OTHER_AGENT)
        await _until(lambda: bool(_closed(loguru_records)))
        await asyncio.sleep(IDLE_S * 2)
        assert _closed(loguru_records) == [_for_idling(OTHER_AGENT)]
        assert fleet.open() == {AGENT}
