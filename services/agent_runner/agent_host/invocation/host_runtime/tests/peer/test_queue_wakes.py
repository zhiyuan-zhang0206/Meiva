import asyncio
from uuid import UUID

from services.agent_runner.agent_host.invocation.host_runtime.peer.queue_workers import (
    QueueWake,
    sweep_next,
)


async def test_large_roster_repair_visits_a_bounded_number_per_tick() -> None:
    loop = asyncio.get_running_loop()
    inbox, outbox = QueueWake(loop), QueueWake(loop)
    agents = {UUID(int=value) for value in range(4_967)}
    for agent in agents:
        inbox.register(agent).clear()
        outbox.register(agent).clear()

    visited: set[UUID | None] = set()
    offset = 0
    for _tick in range(311):
        offset = sweep_next(inbox, outbox, offset)
        batch = {agent for agent, signal in inbox.pending.items() if signal.is_set()}
        assert len(batch) == 16
        assert {agent for agent, signal in outbox.pending.items() if signal.is_set()} == batch
        for agent in batch:
            inbox.pending[agent].clear()
            outbox.pending[agent].clear()
        visited.update(batch)
    assert visited == agents


async def test_commit_from_a_worker_thread_wakes_only_its_registered_agent() -> None:
    inbox = QueueWake(asyncio.get_running_loop())
    sender, other = UUID(int=1), UUID(int=2)
    sender_signal, other_signal = inbox.register(sender), inbox.register(other)
    assert sender_signal.is_set() and other_signal.is_set()
    sender_signal.clear()
    other_signal.clear()

    await asyncio.to_thread(inbox.wake, sender)
    assert sender_signal.is_set()
    assert not other_signal.is_set()

    inbox.stop()
    assert other_signal.is_set()
