"""Interrupt the actual live turn while the delivery lane is waiting on a write."""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path
from uuid import UUID

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextUsage,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.host_local import QUOTA_RETRY_KIND, HarnessTurn
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_session import (
    RecordDrain,
    Terminal,
)
from meiva_meta_harness.agent_host.invocation.settlement.quota_retry import stage_quota_retry
from meiva_meta_harness.agent_host.invocation.settlement.stop_note import stage_stop_note
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact, read_inbound_facts
from meiva_meta_harness.harness.cancel import CancelReport, unobserved_cancel
from meiva_meta_harness.harness.delivery import HarnessInput
from meiva_meta_harness.harness.protocol import HarnessSession
from meiva_meta_harness.harness.session import BackgroundWork

from ..host_fixture import fixture_host, submit_chat


class _Session:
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


class _Driver:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        await self.session.start()
        return self.session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        return HarnessInput.of(batch.key, batch.inbound.content)

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        return False

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        await session.close(reason=reason)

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


def _request(text: str, delivery: InboxDelivery) -> InboundRequest:
    return InboundRequest(
        AGENT, OriginPrincipal("user:fixture"), OperationKey(text), "chat", text, delivery=delivery
    )


async def test_interrupt_while_steer_write_is_outstanding(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    session = _Session()
    sequence = iter(("first", "next"))
    timeline = asyncio.Event()
    delivery = DeliveryService(
        writes,
        system_clock(),
        _Driver(session),
        mint_selection=lambda: next(sequence),
        timeline_changed=lambda _: timeline.set(),
    )
    wake, stop = asyncio.Event(), asyncio.Event()
    first = writes.accept(_request("Root", InboxDelivery.QUEUE)).receipt.inbox_id
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        async with asyncio.timeout(5):
            await timeline.wait()
            assert delivery.running_inputs(AGENT) == (first,)
            old = delivery.running_turn_id(AGENT)
            assert old == "first"
            _ = writes.accept(_request("Steer", InboxDelivery.STEER))
            wake.set()
            await session.writing.wait()
            timeline.clear()
            assert delivery.request_cancel(AGENT, turn_id=old)
            assert await session.interrupted.get() == "input"
            while delivery.running_turn_id(AGENT) != "next":
                await timeline.wait()
                timeline.clear()
            assert delivery.running_inputs(AGENT) == ()
            assert not delivery.request_cancel(AGENT, turn_id=old)
            assert session.interrupted.empty()
            assert len(session.inputs) == 1
    finally:
        stop.set()
        session.release_write.set()
        wake.set()
        await asyncio.wait_for(worker, 5)


def test_quota_retry_preserves_delivery_choice(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    queued = writes.accept(_request("queued input", InboxDelivery.QUEUE)).receipt.inbox_id
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, queued)
        assert fact is not None
        stage_quota_retry(conn, AGENT, (fact,))
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        retried = read_inbound_facts(conn, AGENT, after_id=queued, limit=10)
    assert [(fact.kind, fact.delivery) for fact in retried] == [
        (QUOTA_RETRY_KIND, InboxDelivery.QUEUE)
    ]


def test_repeatedly_interrupted_stop_note_is_bounded(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    inbox_id = submit_chat(writes, "long work")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for index in range(1, 5):
            fact = read_inbound_fact(conn, AGENT, index)
            assert fact is not None
            stage_stop_note(conn, AGENT, interrupted=fact, lost=())
        notes = read_inbound_facts(conn, AGENT, after_id=inbox_id, limit=16)
    assert len(notes) == 3
    assert all(f"inbox #{prior}" in note.content for prior, note in enumerate(notes, 1))
