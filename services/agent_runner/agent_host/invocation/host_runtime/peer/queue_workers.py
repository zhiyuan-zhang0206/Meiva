# meiva:link services/agent_runner/agent_host/invocation/docs/agent-message-delivery.md

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from uuid import UUID

from base.agents.inbox.host_write import AgentFrozenError, NotCurrentHostError
from services.agent_runner.agent_host.invocation.agent_message_delivery import (
    AgentMessageDelivery,
    OutboxSource,
    PeerMessageExchange,
)
from services.agent_runner.agent_host.invocation.external.host_harness import (
    HostHarnessAdapter,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor

_SWEEP_AGENTS = 16
_OUTBOX_BATCH = 32


@dataclass(slots=True)
class QueueWake:
    loop: asyncio.AbstractEventLoop
    pending: dict[OutboxSource, asyncio.Event] = field(default_factory=dict)

    def register(self, agent: OutboxSource) -> asyncio.Event:
        if agent in self.pending:
            raise ValueError("An Agent queue is already registered")
        signal = asyncio.Event()
        self.pending[agent] = signal
        signal.set()
        return signal

    def wake(self, agent: OutboxSource) -> None:
        signal = self.pending.get(agent)
        if signal is not None:
            _ = self.loop.call_soon_threadsafe(signal.set)

    def stop(self) -> None:
        for signal in self.pending.values():
            signal.set()


async def run_inbox(
    turns: HostTurnExecutor,
    harness: HostHarnessAdapter,
    agent: UUID,
    wake: asyncio.Event,
    stop: asyncio.Event,
) -> None:
    while not stop.is_set():
        _ = await wake.wait()
        wake.clear()
        with suppress(AgentFrozenError, NotCurrentHostError):
            while not stop.is_set():
                await harness.quiesce_frozen(agent)
                if await turns.run_next(agent, wake=wake) is None:
                    break


async def run_outbox(
    delivery: AgentMessageDelivery,
    exchange: PeerMessageExchange,
    agent: OutboxSource,
    wake: asyncio.Event,
    stop: asyncio.Event,
    *,
    poll_s: float,
) -> None:
    timeout = None
    while not stop.is_set():
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(wake.wait(), timeout=timeout)
        wake.clear()
        if stop.is_set():
            return
        batch = await delivery.dispatch_batch(agent, exchange, limit=_OUTBOX_BATCH)
        timeout = poll_s if batch.settled < batch.attempted else None
        if batch.settled == _OUTBOX_BATCH:
            wake.set()


async def monitor_residents(
    harness: HostHarnessAdapter, stop: asyncio.Event, *, poll_s: float
) -> None:
    while not stop.is_set():
        await harness.quiesce_frozen_residents()
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)


def sweep_next(inbox: QueueWake, outbox: QueueWake, offset: int) -> int:
    agents = tuple(inbox.pending)
    for step in range(min(len(agents), _SWEEP_AGENTS)):
        agent = agents[(offset + step) % len(agents)]
        inbox.pending[agent].set()
        outgoing = outbox.pending.get(agent)
        if outgoing is not None:
            outgoing.set()
    return (offset + _SWEEP_AGENTS) % len(agents) if agents else 0


async def sweep_queues(inbox: QueueWake, outbox: QueueWake, stop: asyncio.Event) -> None:
    offset = 0
    while not stop.is_set():
        try:
            _ = await asyncio.wait_for(stop.wait(), timeout=1.0)
        except TimeoutError:
            offset = sweep_next(inbox, outbox, offset)
