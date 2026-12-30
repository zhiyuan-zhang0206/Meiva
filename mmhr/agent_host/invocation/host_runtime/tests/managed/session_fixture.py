"""Controlled harness events for host reader tests."""

import asyncio
from collections.abc import AsyncGenerator, Callable, Sequence
from uuid import UUID

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextUsage,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.cancel import CancelReport, unobserved_cancel
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import BackgroundWork
from mmhr.agent_host.invocation.host_local import HarnessTurn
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


class FixtureSession:
    harness = "meiva"
    generation = 1

    def __init__(self) -> None:
        self.output: asyncio.Queue[ArpEvent | None] = asyncio.Queue()
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.interrupted: list[str | None] = []
        self.closed = False

    async def start(self, *, resume: str | None = None) -> None:
        del resume

    async def events(self) -> AsyncGenerator[ArpEvent, None]:
        while (event := await self.output.get()) is not None:
            yield event

    async def close(self, *, reason: str = "closed") -> None:
        del reason
        self.closed = True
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
        await self.session.start()
        return self.session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        del agent, session
        return HarnessInput.of(batch.key, "reason")

    def session_identity(self, session: HarnessSession) -> str:
        del session
        return "session"

    async def broken_by_update(self, session: HarnessSession) -> bool:
        del session
        return False

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        del session, key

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

    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        del agent, session, keys

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        del agent
        await session.close(reason=reason)

    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool:
        if session.harness == "meiva":
            return False
        _ = await session.interrupt(turn_id=turn_id)
        return True

    async def kill_harness(self, agent: UUID) -> None:
        del agent


class ScriptedSession:
    harness = "codex"
    generation = 1

    def __init__(self) -> None:
        self.stream: asyncio.Queue[ArpEvent | None] = asyncio.Queue()
        self.writing = asyncio.Event()
        self.release_write = asyncio.Event()
        self.interrupted: asyncio.Queue[str | None] = asyncio.Queue()
        self.inputs: list[str] = []

    async def start(self, *, resume: str | None = None) -> None:
        pass

    async def close(self, *, reason: str = "closed") -> None:
        self.stream.put_nowait(None)

    async def events(self) -> AsyncGenerator[ArpEvent, None]:
        while (event := await self.stream.get()) is not None:
            yield event

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        self.inputs.extend(entry.key for entry in inputs)
        await self.stream.put(TurnStarted("input", TurnOrigin.INPUT, tuple(self.inputs), 1))

    async def steer(self, command: SteerCommand) -> bool:
        self.writing.set()
        await self.release_write.wait()
        return False

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        self.interrupted.put_nowait(turn_id)
        assert turn_id is not None
        self.stream.put_nowait(TurnFaulted(turn_id, "Interrupted"))
        self.stream.put_nowait(TurnStarted("autonomous", TurnOrigin.HARNESS, (), 1))
        return unobserved_cancel(turn_id=turn_id)

    async def compact(self) -> None:
        raise AssertionError("This fixture does not compact")

    def context_usage(self) -> ContextUsage | None:
        return None

    def background_work(self) -> BackgroundWork:
        return BackgroundWork()


class ScriptedDriver:
    def __init__(self, session: ScriptedSession) -> None:
        self.session = session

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
        await self.session.start()
        return self.session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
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
        return False

    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        del agent, session, keys

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        await session.close(reason=reason)

    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool:
        if session.harness == "meiva":
            return False
        _ = await session.interrupt(turn_id=turn_id)
        return True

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
        return RecordDrain(frozenset())


def inbound_request(text: str, delivery: InboxDelivery) -> InboundRequest:
    return InboundRequest(
        AGENT,
        OriginPrincipal("user:fixture"),
        OperationKey(text),
        InboxKind.USER,
        text,
        delivery=delivery,
    )
