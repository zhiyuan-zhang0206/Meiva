"""Composition wiring for host-local Agent Fork and its turn-boundary hooks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import ManagedBirthService
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.peer import PeerForkAgent
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    ForkResult,
    JSONAnswer,
    UserFork,
    user_json,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.fork import (
    ForkRequest,
    HostForkService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import QueueWake
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal


@dataclass(slots=True)
class ForkHooks:
    service: HostForkService | None = None

    def has_pending(self, agent: UUID) -> bool:
        return self.service is not None and self.service.has_pending(agent)

    async def drain_pending(self, agent: UUID) -> bool:
        return True if self.service is None else await self.service.drain_pending(agent)


def bind_fork_service(
    *,
    process: HostProcess,
    registry: HostRegistry,
    writes: HostLocalWrites,
    births: ManagedBirthService | None,
    delivery_service: DeliveryService,
    harness: RuntimeHarnesses,
    fleet: FleetAliasStore,
    shown_labels: Callable[[UUID], str | None],
    user: OriginPrincipal,
    inbox: QueueWake,
    fork_hooks: ForkHooks,
) -> tuple[HostForkService, PeerForkAgent, Callable[[UserFork], Awaitable[JSONAnswer]]]:
    config = process.config
    fork_service = HostForkService(
        node=config.node,
        config=config,
        meiva_home=process.homes.meiva_home,
        user_home=process.user_home,
        darwin=process.darwin,
        environ=dict(process.environ),
        registry=registry,
        writes=writes,
        births=births,
        is_running=lambda agent: delivery_service.busy(agent) or delivery_service.publishing(agent),
        active_harness=harness.active_harness,
        active_model=harness.running_model,
        active_effort=lambda entry: (
            None if (live := harness.live_model(entry)) is None else live.reasoning_effort
        ),
        alias_for=fleet.alias,
        label_for=shown_labels,
        other_hosts=writes.node.known_hosts - {config.node},
        local_principal=user,
        agent_lock=lambda agent: harness.locks.setdefault(agent, asyncio.Lock()),
        wake_agent=inbox.wake,
        notify_timeline=delivery_service.notify_timeline,
    )
    fork_hooks.service = fork_service

    async def _fork_agent(
        *,
        source_agent: UUID,
        label: str | None,
        prompt: str | None,
        machine: str | None,
        harness: Harness | None,
        model: str | None,
        reasoning_effort: str | None,
        display_to_user: bool,
        parent: UUID | None,
        prompt_kind: InboxKind,
        prompt_principal: str,
    ) -> tuple[UUID, int | None, Harness, str]:
        result = await fork_service.fork(
            ForkRequest(
                source_agent=source_agent,
                label=label,
                prompt=prompt,
                machine=machine,
                harness=harness,
                model=model,
                reasoning_effort=reasoning_effort,
                display_to_user=display_to_user,
                parent=parent,
                prompt_kind=prompt_kind,
                prompt_principal=OriginPrincipal(prompt_principal),
            )
        )
        return (result.agent, result.alias, result.harness, result.model)

    async def _user_fork(request: UserFork) -> JSONAnswer:
        result = await fork_service.fork(
            ForkRequest(
                source_agent=request.agent,
                label=request.label or None,
                prompt=request.prompt,
                display_to_user=True,
                parent=None,
                prompt_kind=InboxKind.USER,
                prompt_principal=user,
            )
        )
        payload = ForkResult(
            agent=result.agent,
            alias=None if result.alias is None else str(result.alias),
            node=result.node,
            harness=result.harness,
            model=result.model,
            reasoning_effort=result.reasoning_effort,
            label=result.label,
            fork_source_agent=request.agent,
            status=result.status,
        )
        return user_json(201 if result.status == "forked" else 202, payload.model_dump(mode="json"))

    return fork_service, _fork_agent, _user_fork


async def run_remote_fork(
    fork_service: HostForkService | None,
    spawner: UUID,
    request: SpawnAgent,
) -> tuple[UUID, int | None]:
    if fork_service is None:
        raise RuntimeError("Agent fork is unavailable on this node")
    result = await fork_service.fork(
        ForkRequest(
            source_agent=UUID(str(request.fork_from)),
            label=request.label,
            prompt=request.prompt,
            machine=request.machine,
            harness=request.harness,
            model=request.model,
            reasoning_effort=request.reasoning_effort,
            display_to_user=request.display_to_user,
            parent=spawner,
            prompt_kind=InboxKind.PEER,
            prompt_principal=OriginPrincipal(f"agent:{spawner}"),
        )
    )
    return result.agent, result.alias
