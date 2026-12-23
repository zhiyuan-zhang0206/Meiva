# meiva:link meiva_meta_harness/agent_host/invocation/docs/agent-message-delivery.md

import asyncio
from dataclasses import dataclass, field
from uuid import UUID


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
