"""A Host stop that begins while the lane looks whether an update broke its session."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import override
from uuid import UUID

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.harness.arp.events import TurnFaulted
from base.clock.tests.fakes import system_clock
from base.lm.harness.protocol import HarnessSession
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_session import (
    RecordDrain,
    Terminal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

from ..host_fixture import fixture_host
from .session_fixture import ScriptedDriver, ScriptedSession, inbound_request


class _Driver(ScriptedDriver):
    """The first session breaks, and the Host stop begins during the check that finds it."""

    def __init__(self) -> None:
        super().__init__(ScriptedSession())
        self.opened: list[ScriptedSession] = []
        self.closed: list[HarnessSession] = []
        self.stopping = False

    @override
    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        session = ScriptedSession()
        self.opened.append(session)
        return session

    @override
    async def broken_by_update(self, session: HarnessSession) -> bool:
        self.stopping = True
        return True

    @override
    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        await super().close_session(agent, session, reason=reason)
        self.closed.append(session)

    @override
    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        return RecordDrain(
            frozenset(f.receipt.inbox_id for turn in submitted for f in turn.members)
        )


async def _until(done: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not done():
            await asyncio.sleep(0.01)


async def test_no_session_opens_after_a_host_stop_began_during_the_check(tmp_path: Path) -> None:
    writes, driver = fixture_host(tmp_path), _Driver()
    selections = iter(range(1000))
    service = DeliveryService(
        writes,
        system_clock(),
        driver,
        mint_selection=lambda: f"selection-{next(selections)}",
        block_new_claims=lambda: driver.stopping,
    )
    wake, stop = asyncio.Event(), asyncio.Event()
    lane = asyncio.create_task(service.run_inbox(AGENT, wake, stop))
    try:
        _ = writes.accept(inbound_request("first", InboxDelivery.QUEUE))
        wake.set()
        await _until(lambda: service.running_turn_id(AGENT) is not None)
        [first] = driver.opened
        first.stream.put_nowait(TurnFaulted("input", "the turn ended"))
        await _until(lambda: not service.busy(AGENT))
        _ = writes.accept(inbound_request("second", InboxDelivery.QUEUE))
        wake.set()
        await _until(lambda: driver.closed == [first])
        await asyncio.sleep(0.2)
        assert driver.opened == [first]
        driver.stopping = False
        service.wake_all()
        await _until(lambda: len(driver.opened) == 2 and driver.opened[1].inputs != [])
        assert driver.closed == [first]
    finally:
        stop.set()
        service.wake_all()
        await asyncio.wait_for(lane, 10)
