"""Compose explicitly requested cross-harness restarts."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from uuid import UUID

from base.api_contracts.agent_contract import Harness, HarnessAdapterKind, harness_adapter_facts
from meiva.support.host_sdk import RestartSelf
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    WorkerIdentity,
)

from ..capabilities.lifecycle_capability import LifecycleAccess
from ..capabilities.user.contracts import (
    HarnessRestartTarget,
    HarnessTransition,
    PendingHarnessRestart,
    StoredRuntimePin,
)
from ..interactions.runtime_overrides import RuntimeHarnesses
from ..provider_settings import HarnessRestartCatalogue
from .delivery import DeliveryService
from .host_process import HostProcess
from .queue_workers import QueueWake


class HarnessRestarts:
    def __init__(
        self,
        *,
        available: Callable[[UUID, HarnessRestartTarget], Awaitable[bool]],
        switch: Callable[[UUID, PendingHarnessRestart], Awaitable[bool]],
        pending: Callable[[UUID], PendingHarnessRestart | None],
        queue_restart: Callable[
            [UUID, PendingHarnessRestart, str, Callable[[], None]], Awaitable[None]
        ],
        current: Callable[[UUID], Harness | None],
        notify: Callable[[UUID], None],
        clock: Callable[[], datetime],
    ) -> None:
        self.available = available
        self.switch = switch
        self.pending = pending
        self.queue_restart = queue_restart
        self.current = current
        self.notify = notify
        self.clock = clock

    async def admit(self, agent: UUID) -> bool:
        restart = self.pending(agent)
        if restart is None:
            return True
        current = self.current(agent)
        if (
            current is restart.transition.from_harness
            and await self.available(agent, restart.target)
            and restart == self.pending(agent)
            and self.current(agent) is current
            and await self.switch(agent, restart)
        ):
            return True
        return self.current(agent) is current

    async def request_restart(
        self, agent: UUID, request: RestartSelf, authorize: Callable[[], None]
    ) -> None:
        current = self.current(agent)
        overlay = request.config_overlay
        if current is None or current is overlay.harness:
            raise ValueError("Self restart requires a different available harness")
        target = HarnessRestartTarget(
            harness=overlay.harness,
            model=overlay.llm_model,
            reasoning_effort=overlay.reasoning_effort,
        )
        if not await self.available(agent, target):
            raise ValueError("The requested harness cannot run this model on this host")
        authorize()
        if self.current(agent) is not current:
            raise ValueError("The caller's harness changed during validation")
        transition = HarnessTransition(
            from_harness=current,
            to_harness=target.harness,
            reason="the Agent requested a switch at turn end",
            decided_at=self.clock(),
            wake=True,
        )
        await self.queue_restart(
            agent,
            PendingHarnessRestart(target=target, transition=transition),
            request.message,
            authorize,
        )
        self.notify(agent)


def bind_harness_restarts(
    process: HostProcess,
    harnesses: RuntimeHarnesses,
    delivery_service: DeliveryService,
    inbox: QueueWake,
    roster: dict[UUID, Harness],
    workers: dict[UUID, WorkerIdentity],
    lifecycle: LifecycleAccess,
    *,
    catalogue: HarnessRestartCatalogue | None = None,
) -> HarnessRestartCatalogue:
    config = process.config
    catalogue = catalogue or HarnessRestartCatalogue(
        config,
        process.user_home,
        host_home=process.homes.host_home,
        meiva_home=process.homes.meiva_home,
        environ=process.environ,
        clock=process.clock.now,
    )

    async def available(agent: UUID, entry: HarnessRestartTarget) -> bool:
        if harness_adapter_facts(entry.harness).kind is HarnessAdapterKind.EXTERNAL_CLI:
            return await catalogue.supports(entry.harness, entry.model, entry.reasoning_effort)
        fallback = process.meiva_harness_fallbacks
        configured = harnesses.store.entries[agent]
        if fallback is None or (
            configured.meiva_harness_fallback is None and configured.meiva_harness is None
        ):
            return False
        pin = StoredRuntimePin(
            harness=entry.harness, model=entry.model, reasoning_effort=entry.reasoning_effort
        )
        try:
            profile = harnesses.store.effective(agent, pin)
            return await asyncio.to_thread(fallback.prepare, profile)
        except (OSError, ValueError):
            return False

    def notify(agent: UUID) -> None:
        inbox.wake(agent)
        delivery_service.notify_timeline(agent)

    harnesses.notify_handoff = notify
    restarts = HarnessRestarts(
        available=available,
        switch=partial(harnesses.apply_restart, roster=roster, workers=workers),
        pending=harnesses.store.pending,
        queue_restart=harnesses.queue_restart,
        current=harnesses.active_harness,
        notify=notify,
        clock=process.clock.now,
    )
    harnesses.admit_restart = restarts.admit
    if config.enable_sdk:
        lifecycle.restart = restarts.request_restart
    return catalogue
