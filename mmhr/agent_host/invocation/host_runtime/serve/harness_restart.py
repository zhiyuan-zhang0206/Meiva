"""Compose the changes of what an Agent runs on: the user's, and its own switch."""

from functools import partial
from uuid import UUID

from base.api_contracts.runtime.agent.agent_contract import Harness

from ..capabilities.lifecycle_capability import LifecycleAccess
from ..interactions.runtime_overrides import RuntimeHarnesses
from ..provider_settings import HarnessRestartCatalogue
from .delivery import DeliveryService
from .host_process import HostProcess
from .queue_workers import QueueWake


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
    lifecycle: LifecycleAccess,
    *,
    catalogue: HarnessRestartCatalogue,
) -> None:
    def notify(agent: UUID) -> None:
        inbox.wake(agent)
        delivery_service.notify_timeline(agent)

    harnesses.notify = notify
    harnesses.admit_change = partial(harnesses.admit, roster=roster)
    harnesses.check_model = catalogue.check_model
    harnesses.prepare_meiva_harness = process.meiva_harness.prepare
    if process.config.enable_sdk:
        lifecycle.restart = harnesses.restart
