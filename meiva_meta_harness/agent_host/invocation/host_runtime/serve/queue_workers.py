# meiva:link meiva_meta_harness/agent_host/invocation/docs/agent-message-delivery.md

import asyncio
from dataclasses import dataclass, field
from uuid import UUID

_SWEEP_AGENTS = 16


@dataclass(slots=True)
class QueueWake:
    loop: asyncio.AbstractEventLoop
    pending: dict[UUID, asyncio.Event] = field(default_factory=dict)

    def register(self, agent: UUID) -> asyncio.Event:
        if agent in self.pending:
            raise ValueError("An Agent queue is already registered")
        signal = asyncio.Event()
        self.pending[agent] = signal
        signal.set()
        return signal

    def wake(self, agent: UUID) -> None:
        signal = self.pending.get(agent)
        if signal is not None:
            _ = self.loop.call_soon_threadsafe(signal.set)

    def stop(self) -> None:
        for signal in self.pending.values():
            signal.set()


async def run_inbox(
    delivery_service: object,
    agent: UUID,
    wake: asyncio.Event,
    stop: asyncio.Event,
) -> None:
    run = delivery_service.run_inbox  # type: ignore[attr-defined]
    await run(agent, wake, stop)


def sweep_next(inbox: QueueWake, offset: int) -> int:
    agents = tuple(inbox.pending)
    for step in range(min(len(agents), _SWEEP_AGENTS)):
        agent = agents[(offset + step) % len(agents)]
        inbox.pending[agent].set()
    return (offset + _SWEEP_AGENTS) % len(agents) if agents else 0


async def sweep_queues(inbox: QueueWake, stop: asyncio.Event) -> None:
    offset = 0
    while not stop.is_set():
        try:
            _ = await asyncio.wait_for(stop.wait(), timeout=1.0)
        except TimeoutError:
            offset = sweep_next(inbox, offset)
