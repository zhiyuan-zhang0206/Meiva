"""Verify that unexpected harness exceptions are isolated to a single delivery lane."""

import asyncio
from collections.abc import AsyncGenerator, Callable, Sequence
from pathlib import Path
from typing import override
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import ArpEvent, ContextUsage
from base.clock.tests.fakes import system_clock
from base.lm.harness.cancel import CancelReport, unobserved_cancel
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import BackgroundWork
from mmhr.agent_host.invocation.host_local import HarnessTurn
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_session import (
    RecordDrain,
    Terminal,
)
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.peer_contract.tests.ids import AGENT

from ..host_fixture import fixture_host


class _VendorSDKError(Exception):
    """Custom exception not inheriting from OSError, RuntimeError, or ValueError."""


class _FailingSession:
    harness = "claude_code"
    generation = 1

    def __init__(
        self,
        *,
        deliver_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self.deliver_error = deliver_error
        self.close_error = close_error
        self.stream: asyncio.Queue[ArpEvent | None] = asyncio.Queue()
        self.closed = asyncio.Event()
        self.delivered = asyncio.Event()
        self.recovered = asyncio.Event()
        self.close_reasons: list[str] = []

    async def start(self, *, resume: str | None = None) -> None:
        pass

    async def close(self, *, reason: str = "closed") -> None:
        self.close_reasons.append(reason)
        self.closed.set()
        if self.close_error is not None:
            raise self.close_error
        self.stream.put_nowait(None)

    async def events(self) -> AsyncGenerator[ArpEvent, None]:
        while (event := await self.stream.get()) is not None:
            yield event

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        del inputs
        self.delivered.set()
        if self.deliver_error is not None:
            error, self.deliver_error = self.deliver_error, None
            raise error
        self.recovered.set()

    async def steer(self, command: SteerCommand) -> bool:
        del command
        return False

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        return unobserved_cancel(turn_id=turn_id)

    async def compact(self) -> None:
        raise AssertionError("This fixture does not compact")

    def context_usage(self) -> ContextUsage | None:
        return None

    def background_work(self) -> BackgroundWork:
        return BackgroundWork()


class _Driver:
    def __init__(
        self,
        session: _FailingSession,
        *,
        open_error: Exception | None = None,
    ) -> None:
        self.session = session
        self.open_error = open_error
        self.open_attempted = asyncio.Event()

    async def startup(self, agent: UUID) -> frozenset[int]:
        del agent
        return frozenset()

    async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
        del agent, publishing
        return False

    async def decide(self, agent: UUID, undecided: frozenset[int]) -> RecordDrain:
        del agent
        return RecordDrain(frozenset(), undecided=undecided)

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        del agent, first
        self.open_attempted.set()
        if self.open_error is not None:
            raise self.open_error
        await self.session.start()
        return self.session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        del agent, session
        return HarnessInput.of(batch.key, batch.inbound.content)

    def session_identity(self, session: HarnessSession) -> str:
        del session
        return "session"

    async def broken_by_update(self, session: HarnessSession) -> bool:
        del session
        return False

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        del session, key

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        del agent, session, event
        return False

    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        del agent, session, keys

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        del agent
        await session.close(reason=reason)

    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool:
        return False

    async def kill_harness(self, agent: UUID) -> None:
        del agent

    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        del agent, session, writer_alive, terminal, submitted
        return RecordDrain(frozenset())


def _request(text: str) -> InboundRequest:
    return InboundRequest(
        AGENT,
        OriginPrincipal("user:fixture"),
        OperationKey(text),
        InboxKind.USER,
        text,
        delivery=InboxDelivery.QUEUE,
    )


async def test_run_lane_isolates_custom_exception_from_open_session(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    session = _FailingSession()
    driver = _Driver(session, open_error=_VendorSDKError("missing session"))
    delivery = DeliveryService(writes, system_clock(), driver, mint_selection=lambda: "sel")
    wake, stop = asyncio.Event(), asyncio.Event()
    _ = writes.accept(_request("hello"))
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        async with asyncio.timeout(5):
            _ = await driver.open_attempted.wait()
            await asyncio.sleep(0.05)
            assert not worker.done()
    finally:
        stop.set()
        wake.set()
        await asyncio.wait_for(worker, 5)


@pytest.mark.parametrize("close_error", [None, _VendorSDKError("close boom")])
async def test_run_lane_isolates_custom_exception_from_deliver_and_closes_session(
    tmp_path: Path, close_error: Exception | None
) -> None:
    writes = fixture_host(tmp_path)
    session = _FailingSession(
        deliver_error=_VendorSDKError("sdk boom"),
        close_error=close_error,
    )
    driver = _Driver(session)
    delivery = DeliveryService(writes, system_clock(), driver, mint_selection=lambda: "sel")
    wake, stop = asyncio.Event(), asyncio.Event()
    _ = writes.accept(_request("hello"))
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        async with asyncio.timeout(5):
            _ = await session.delivered.wait()
            _ = await session.closed.wait()
            if close_error is not None:
                await asyncio.sleep(0.05)
                assert not session.recovered.is_set(), "no new session while the old one may run"
                session.close_error = None
            _ = await session.recovered.wait()
            assert not worker.done()
            assert set(session.close_reasons) == {"harness command failed"}
    finally:
        stop.set()
        wake.set()
        await asyncio.wait_for(worker, 5)


class _SettlingDriver(_Driver):
    """Settles one Agent only when told to, and fails first if asked."""

    def __init__(self, session: _FailingSession, *, failures: int = 0) -> None:
        super().__init__(session)
        self.failures = failures
        self.settling, self.release = asyncio.Event(), asyncio.Event()
        self.order: list[str] = []

    @override
    async def startup(self, agent: UUID) -> frozenset[int]:
        self.order.append("settle")
        self.settling.set()
        if self.failures:
            self.failures -= 1
            raise OSError("the record could not be read")
        _ = await self.release.wait()
        return frozenset()

    @override
    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        self.order.append("open")
        return await super().open_session(agent, first)


async def test_a_lane_offers_nothing_before_the_previous_host_is_settled(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    session = _FailingSession()
    driver = _SettlingDriver(session, failures=1)
    delivery = DeliveryService(writes, system_clock(), driver, mint_selection=lambda: "sel")
    wake, stop = asyncio.Event(), asyncio.Event()
    _ = writes.accept(_request("hello"))
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        async with asyncio.timeout(5):
            _ = await driver.settling.wait()
            await asyncio.sleep(0.05)
            # The failure stays in this lane, which waits for its next wake.
            assert driver.order == ["settle"] and not worker.done()
            wake.set()
            await asyncio.sleep(0.05)
            assert driver.order == ["settle", "settle"]
            driver.release.set()
            _ = await session.delivered.wait()
        assert driver.order == ["settle", "settle", "open"]
    finally:
        stop.set()
        wake.set()
        await asyncio.wait_for(worker, 5)


async def test_a_switch_settles_the_previous_host_first(tmp_path: Path) -> None:
    driver = _SettlingDriver(_FailingSession())
    delivery = DeliveryService(
        fixture_host(tmp_path), system_clock(), driver, mint_selection=lambda: "sel"
    )
    retired = asyncio.create_task(delivery.quiesce(AGENT))
    async with asyncio.timeout(5):
        _ = await driver.settling.wait()
        assert not retired.done()
        driver.release.set()
        await retired
        await delivery.quiesce(AGENT)
    assert driver.order == ["settle"]
