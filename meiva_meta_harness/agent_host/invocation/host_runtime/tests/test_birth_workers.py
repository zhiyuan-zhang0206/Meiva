import asyncio
from typing import cast
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.agent_message_delivery import (
    NODE_OUTBOX,
    AgentMessageBatch,
    AgentMessageDelivery,
    OutboxSource,
    PeerMessageExchange,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.birth_workers import BirthWorkers
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import QueueWake
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT


class _Delivery:
    def __init__(self) -> None:
        self.dispatched: list[OutboxSource] = []

    async def dispatch_batch(
        self, source: OutboxSource, _exchange: object, *, limit: int
    ) -> AgentMessageBatch:
        assert limit > 0
        self.dispatched.append(source)
        return AgentMessageBatch(0, 0)


class _Config:
    poll_s = 1.0


class _Process:
    config = _Config()


async def test_an_agent_without_a_host_turn_worker_still_has_its_outbox_sent() -> None:
    # A Cloud Personal Agent has no Bridge and runs no turns here, but it writes its own outbox.
    cloud: UUID = AGENT
    delivery, stop = _Delivery(), asyncio.Event()
    loop = asyncio.get_running_loop()
    unused = cast(object, None)
    async with asyncio.TaskGroup() as tasks:
        workers = BirthWorkers(
            tasks=tasks,
            process=_Process(),  # pyright: ignore[reportArgumentType]
            home=unused,  # pyright: ignore[reportArgumentType]
            writes=unused,  # pyright: ignore[reportArgumentType]
            stop=stop,
            active={cloud},
            inbox=QueueWake(loop),
            outbox=QueueWake(loop),
            delivery=cast(AgentMessageDelivery, delivery),
            exchange=cast(PeerMessageExchange, unused),
            harness=unused,  # pyright: ignore[reportArgumentType]
            delivery_service=unused,  # pyright: ignore[reportArgumentType]
            roster={},
            workers={},
            workspaces={},
            bridged=set(),
        )
        workers.start_active(frozenset({cloud}))
        async with asyncio.timeout(5):
            while set(delivery.dispatched) != {cloud, NODE_OUTBOX}:
                await asyncio.sleep(0)
        assert workers.inbox.pending == {}
        stop.set()
        workers.outbox.stop()
