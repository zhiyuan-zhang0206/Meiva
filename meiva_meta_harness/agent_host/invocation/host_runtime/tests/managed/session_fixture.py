"""Controlled harness events for host reader tests."""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from uuid import UUID

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextUsage,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_session import (
    RecordDrain,
    Terminal,
)
from meiva_meta_harness.harness.cancel import CancelReport, unobserved_cancel
from meiva_meta_harness.harness.delivery import HarnessInput
from meiva_meta_harness.harness.protocol import HarnessSession
from meiva_meta_harness.harness.session import BackgroundWork


class FixtureSession:
    harness = "meiva"
    generation = 1

    def __init__(self) -> None:
        self.output: asyncio.Queue[ArpEvent | None] = asyncio.Queue()
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.interrupted: list[str | None] = []

    async def start(self, *, resume: str | None = None) -> None:
        del resume

    async def events(self) -> AsyncGenerator[ArpEvent, None]:
        while (event := await self.output.get()) is not None:
            yield event

    async def close(self, *, reason: str = "closed") -> None:
        del reason
        self.output.put_nowait(None)

    def _start_background(self, key: str) -> None:
        self.output.put_nowait(TurnStarted(key, TurnOrigin.HARNESS, (), self.generation))

    async def compact(self) -> None:
        self._start_background("background-first")

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        del inputs
        raise AssertionError("Reason input must stay pending during this test")

    async def steer(self, command: SteerCommand) -> bool:
        del command
        return False

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        self.interrupted.append(turn_id)
        assert turn_id == "background-first"
        self.output.put_nowait(TurnFaulted(turn_id, "fixture interruption"))
        self._start_background("background-next")
        return unobserved_cancel(turn_id=turn_id)

    def context_usage(self) -> ContextUsage | None:
        return None

    def background_work(self) -> BackgroundWork:
        return BackgroundWork()


class FixtureSessionDriver:
    def __init__(self, session: FixtureSession) -> None:
        self.session = session

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        del agent, first
        await self.session.start()
        return self.session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        del agent, session
        return HarnessInput.of(batch.key, "reason")

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        del agent, session
        if isinstance(event, TurnStarted):
            self.session.started.put_nowait(event.turn_id)
        return False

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

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        del agent
        await session.close(reason=reason)
