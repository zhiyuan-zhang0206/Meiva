import asyncio
from collections.abc import Awaitable, Callable, MutableSet
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.db.sqlite.schema import SchemaVersionError
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, NotStarted
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import (
    QueueWake,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner

from ..birth import ManagedBirthService, ManagedBirthState, fresh_agent
from ..config import AgentConfig
from ..host_db.fleet_aliases import FleetAliasStore
from ..interactions.runtime_overrides import RuntimeHarnesses
from ..provider_settings import CheckModel
from ..provision import ensure_placement_directory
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
    harness: RuntimeHarnesses
    delivery_service: DeliveryService
    roster: dict[UUID, Harness]
    bridge_agents: MutableSet[UUID]
    # End an Agent's schedules here, and read every schedule again; the Host sets both once its
    # schedule engine exists.
    release_schedules: Callable[[UUID], None] = field(default=lambda _agent: None, repr=False)
    reload_schedules: Callable[[], None] = field(default=lambda: None, repr=False)
    lanes: dict[UUID, asyncio.Task[None]] = field(default_factory=dict[UUID, asyncio.Task[None]])

    def start_active(self, client_run: frozenset[UUID]) -> None:
        for agent in self.active - client_run:
            self.start_managed(agent)

    def start_managed(self, agent: UUID) -> None:
        self.lanes[agent] = self.tasks.create_task(
            self.delivery_service.run_inbox(agent, self.inbox.register(agent), self.stop)
        )

    async def release(self, agent: UUID) -> bool:
        """Stop running this Agent here: its schedules, then its lane and CLI are closed.
        False if the CLI could not be closed."""
        self.active.discard(agent)
        await asyncio.to_thread(self.release_schedules, agent)
        task = self.lanes.pop(agent, None)
        if task is None:
            return True
        self.delivery_service.leave(agent)
        await asyncio.shield(task)
        _ = self.inbox.pending.pop(agent, None)
        return self.delivery_service.forget(agent)

    async def resume(self, agent: UUID) -> None:
        """Run an Agent, and its schedules, again after a move that did not happen."""
        if agent in self.writes.unstarted:
            return
        self.active.add(agent)
        if agent not in self.lanes:
            self.start_managed(agent)
        await asyncio.to_thread(self.reload_schedules)

    def forget(self, agent: UUID) -> None:
        """Drop an Agent that now lives on another Host."""
        self.active.discard(agent)
        _ = self.writes.unstarted.pop(agent, None)
        _ = self.roster.pop(agent, None)
        self.harness.forget(agent)

    async def register(self, entry: AgentConfig) -> None:
        """Run an Agent the registry has.

        One that cannot start stays registered, as at boot: `writes.unstarted` has the reason, and
        the error names the Agent, so that whoever asked does not create it again."""
        if entry.agent in self.active:
            return
        try:
            await self._start(entry)
        except (Exception, SchemaVersionError) as error:
            self.writes.unstarted[entry.agent] = NotStarted(f"it could not start: {error}")
            raise self.writes.not_started(entry.agent) from error

    async def _start(self, entry: AgentConfig) -> None:
        if self.stop.is_set():
            raise RuntimeError("Host is stopping")
        # A claimed session runs its own turns, so its Agent gets no provider launch settings and
        # no inbox worker here, exactly as when the Host loads it at boot.
        bridged = entry.runner is Runner.BRIDGE
        settings = None
        # An Agent that switched harness, and then moved here, opens its next session on that one.
        resumed = self.harness.store.resume_entry(entry)
        if not bridged:
            settings = await asyncio.to_thread(self.harness.prepare_birth, resumed)
        _ = await asyncio.to_thread(ensure_placement_directory, self.writes, entry.agent)
        await asyncio.to_thread(self.writes.activate, entry.agent)
        self.harness.register_birth(entry, settings)
        self.roster[entry.agent] = resumed.harness
        self.active.add(entry.agent)
        _ = self.writes.unstarted.pop(entry.agent, None)
        if bridged:
            self.bridge_agents.add(entry.agent)
        else:
            self.start_managed(entry.agent)
        # One that moved here brought its schedules.
        await asyncio.to_thread(self.reload_schedules)


async def start_birth_service(
    managed: ManagedBirthState | None,
    sdk: HostSDKServer | None,
    fleet: FleetAliasStore,
    alias_at_birth: Callable[[UUID], Awaitable[int | None]],
    workers: BirthWorkers,
    check_model: CheckModel,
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
        fleet,
        alias_at_birth,
        clock.now,
        partial(fresh_agent, clock),
        workers.register,
        workers.stop,
        active=workers.active,
        peer_nodes=workers.writes.node.known_hosts - {workers.writes.node.local_node},
        check_model=check_model,
        current_harness=workers.roster.get,
    )
    sdk.register_managed_births(service)
    return service
