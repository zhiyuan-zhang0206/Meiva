"""Compose explicitly requested cross-harness restarts."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from uuid import UUID

from base.api_contracts.agent_contract import Harness, HarnessAdapterKind, harness_adapter_facts
from meiva.support.host_sdk import RestartSelf
from meiva_meta_harness.agent_host.invocation.completion import to_its_end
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

_log = logging.getLogger(__name__)


class HarnessRestarts:
    def __init__(
        self,
        *,
        check: Callable[[UUID, HarnessRestartTarget], Awaitable[HarnessRestartTarget]],
        switch: Callable[[UUID, PendingHarnessRestart], Awaitable[bool]],
        pending: Callable[[UUID], PendingHarnessRestart | None],
        queue_restart: Callable[[UUID, PendingHarnessRestart, str], Awaitable[None]],
        current: Callable[[UUID], Harness | None],
        notify: Callable[[UUID], None],
        clock: Callable[[], datetime],
    ) -> None:
        self.check = check
        self.switch = switch
        self.pending = pending
        self.queue_restart = queue_restart
        self.current = current
        self.notify = notify
        self.clock = clock

    async def _available(self, agent: UUID, target: HarnessRestartTarget) -> bool:
        try:
            _ = await self.check(agent, target)
        except ValueError as exc:
            _log.warning("Agent %s keeps its harness: %s", agent, exc)
            return False
        return True

    async def admit(self, agent: UUID) -> bool:
        restart = self.pending(agent)
        if restart is None:
            return True
        current = self.current(agent)
        if (
            current is restart.transition.from_harness
            and await self._available(agent, restart.target)
            and restart == self.pending(agent)
            and self.current(agent) is current
            and await self.switch(agent, restart)
        ):
            return True
        return self.current(agent) is current

    async def request_restart(self, agent: UUID, request: RestartSelf) -> None:
        current = self.current(agent)
        overlay = request.config_overlay
        if current is None or current is overlay.harness:
            raise ValueError("Self restart requires a different available harness")
        target = await self.check(
            agent,
            HarnessRestartTarget(
                harness=overlay.harness,
                model=overlay.llm_model,
                reasoning_effort=overlay.reasoning_effort,
            ),
        )
        if self.current(agent) is not current:
            raise ValueError("The caller's harness changed during validation")
        transition = HarnessTransition(
            from_harness=current,
            to_harness=target.harness,
            reason="the Agent requested a switch at turn end",
            decided_at=self.clock(),
            wake=True,
        )
        restart = PendingHarnessRestart(target=target, transition=transition)

        async def queue() -> None:
            await self.queue_restart(agent, restart, request.message)
            self.notify(agent)

        await to_its_end(queue())


def harness_catalogue(process: HostProcess) -> HarnessRestartCatalogue:
    return HarnessRestartCatalogue(
        process.config,
        process.user_home,
        host_home=process.homes.host_home,
        meiva_home=process.homes.meiva_home,
        environ=process.environ,
        meiva_harness_environ=process.schedules.environ,
        clock=process.clock.now,
        uid=process.euid,
    )


def bind_harness_restarts(
    process: HostProcess,
    harnesses: RuntimeHarnesses,
    delivery_service: DeliveryService,
    inbox: QueueWake,
    roster: dict[UUID, Harness],
    workers: dict[UUID, WorkerIdentity],
    lifecycle: LifecycleAccess,
    *,
    catalogue: HarnessRestartCatalogue,
) -> None:
    config = process.config

    async def check(agent: UUID, target: HarnessRestartTarget) -> HarnessRestartTarget:
        model, effort = await catalogue.check_model(
            target.harness, target.model, target.reasoning_effort
        )
        checked = target.model_copy(update={"model": model, "reasoning_effort": effort})
        if harness_adapter_facts(target.harness).kind is HarnessAdapterKind.EXTERNAL_CLI:
            return checked
        if harnesses.store.entries[agent].meiva_harness is None:
            raise ValueError("This Agent has no Meiva Harness thread, so it cannot switch to it")
        pin = StoredRuntimePin(harness=target.harness, model=model, reasoning_effort=effort)
        try:
            profile = harnesses.store.effective(agent, pin)
            prepared = await asyncio.to_thread(process.meiva_harness.prepare, profile)
        except OSError as exc:
            raise ValueError(f"The Meiva Harness could not be prepared: {exc}") from exc
        if not prepared:
            raise ValueError("The Meiva Harness could not be prepared for this model")
        return checked

    def notify(agent: UUID) -> None:
        inbox.wake(agent)
        delivery_service.notify_timeline(agent)

    harnesses.notify_handoff = notify
    restarts = HarnessRestarts(
        check=check,
        switch=partial(harnesses.apply_restart, roster=roster, workers=workers),
        pending=harnesses.store.pending,
        queue_restart=harnesses.queue_restart,
        current=harnesses.active_harness,
        notify=notify,
        clock=process.clock.now,
    )
    harnesses.admit_restart = restarts.admit
    harnesses.check_model = catalogue.check_model
    if config.enable_sdk:
        lifecycle.restart = restarts.request_restart
