import asyncio
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import (
    QueueWake,
    run_outbox,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    WorkerIdentity,
    managed_worker,
)

from ...agent_message_delivery import (
    NODE_OUTBOX,
    AgentMessageDelivery,
    OutboxSource,
    PeerMessageExchange,
)
from ..birth import ManagedBirthService, ManagedBirthState, fresh_agent
from ..config import AgentConfig, ManagedBirthFacts
from ..host_db.agent_numbers import HistoricalAgentNumbers
from ..interactions.runtime_overrides import RuntimeHarnesses
from ..provision import ProvisionedHost, ensure_placement_directory
from ..sdk.host_sdk import HostSDKServer
from .delivery import DeliveryService
from .host_process import HostProcess


@dataclass(slots=True)
class BirthWorkers:
    tasks: asyncio.TaskGroup
    process: HostProcess
    home: Path
    writes: HostLocalWrites
    stop: asyncio.Event
    active: set[UUID]
    inbox: QueueWake
    outbox: QueueWake
    delivery: AgentMessageDelivery | None
    exchange: PeerMessageExchange
    harness: RuntimeHarnesses
    delivery_service: DeliveryService
    roster: dict[UUID, Harness]
    births: dict[UUID, ManagedBirthFacts]
    workers: dict[UUID, WorkerIdentity]
    workspaces: dict[UUID, Path]
    bridged: set[UUID]

    def start_active(self, attached: frozenset[UUID]) -> None:
        for agent in self.active:
            if agent not in attached:
                self.start_managed(agent)
            self.start_sender(agent)
        self.start_node_outbox()

    def start_managed(self, agent: UUID) -> None:
        _ = self.tasks.create_task(
            self.delivery_service.run_inbox(agent, self.inbox.register(agent), self.stop)
        )

    def start_sender(self, agent: UUID) -> None:
        self._start_outbox(agent)

    # The node's own outbox (`host.db`) carries what its node schedules send.
    def start_node_outbox(self) -> None:
        self._start_outbox(NODE_OUTBOX)

    def _start_outbox(self, source: OutboxSource) -> None:
        if self.delivery is not None:
            _ = self.tasks.create_task(
                run_outbox(
                    self.delivery,
                    self.exchange,
                    source,
                    self.outbox.register(source),
                    self.stop,
                    poll_s=self.process.config.poll_s,
                )
            )

    async def register(self, entry: AgentConfig) -> None:
        if entry.agent in self.active:
            return
        if self.stop.is_set():
            raise RuntimeError("Host is stopping")
        facts = entry.managed_birth
        if facts is None:
            raise ValueError("New Agent has no permitted managed birth")
        # A claimed session runs its own turns, so its Agent gets no provider launch settings and
        # no inbox worker here, exactly as when the Host loads it at boot.
        bridged = await asyncio.to_thread(self.writes.has_bridge_home, entry.agent)
        settings = None
        if not bridged:
            settings = await asyncio.to_thread(self.harness.prepare_birth, entry)
            _ = await asyncio.to_thread(ensure_placement_directory, self.writes, entry.agent)
            await asyncio.to_thread(self.writes.activate, entry.agent)
        self.harness.register_birth(entry, settings)
        self.roster[entry.agent] = entry.harness
        self.births[entry.agent] = facts
        worker = managed_worker(facts, entry.model)
        if worker is not None:
            self.workers[entry.agent] = worker
        self.workspaces[entry.agent] = entry.workspace
        self.active.add(entry.agent)
        if bridged:
            self.bridged.add(entry.agent)
        else:
            self.start_managed(entry.agent)
        self.start_sender(entry.agent)


async def start_birth_service(
    managed: ManagedBirthState | None,
    sdk: HostSDKServer | None,
    provisioned: ProvisionedHost,
    workers: BirthWorkers,
    *,
    historical_numbers: HistoricalAgentNumbers | None = None,
) -> ManagedBirthService | None:
    if managed is None:
        return None
    if sdk is None:
        raise ValueError("Managed child creation requires the local Host SDK")
    clock = workers.process.clock
    service = await asyncio.to_thread(
        ManagedBirthService,
        managed,
        workers.writes,
        provisioned.aliases,
        clock.now,
        partial(fresh_agent, clock),
        workers.register,
        workers.stop,
        active=workers.active,
        peer_nodes=workers.writes.node.known_hosts - {workers.writes.node.local_node},
        historical_numbers=historical_numbers,
    )
    sdk.register_managed_births(service)
    return service
