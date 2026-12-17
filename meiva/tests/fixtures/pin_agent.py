# meiva:link meiva/tests/fixtures/docs/sdk-composition.md

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from random import SystemRandom

import pytest

import meiva
from agent.execution.protocol import ExecLaunch
from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.context.identity import AgentIdentity, ExternalLease
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.configuration import clock_config_from_boot
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config.tests.configuration import snapshot_process_config
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.turn_identity import HostedServiceResources, HostedTurnResources
from base.paths.home import resolve_meiva_home
from meiva.boot import derived_clients
from meiva.sdk_surface import process_context


@pytest.fixture
async def hosted_resources() -> AsyncGenerator[HostedTurnResources]:
    """An explicit test service owns watcher/completion results until fixture join."""
    service = HostedServiceResources()
    try:
        yield await service.turn()
    finally:
        await service.aclose()


# meiva:note
# Clients over a snapshot of the process configuration, for a pinned agent whose test supplied none.
def snapshot_clients() -> ClientSet:
    config = snapshot_process_config()
    return derived_clients(config, ConfiguredMachineIdentity(config))


def pin_agent(
    agent_id: int | None,
    *,
    owns_loop: bool = True,
    actor: str | None = None,
    lease: ExternalLease | None = None,
    incarnation: RuntimeIncarnation | None = None,
    clock_factory: Callable[[], Clock] | None = None,
    clients: ClientSet | None = None,
    machine: MachineIdentityReader | None = None,
    harness: Harness = Harness.MEIVA,
    meiva_home: Path | None = None,
) -> None:
    bound = getattr(meiva, "context", None)
    process_context.bind_context(
        MeivaContext(
            meiva_home=resolve_meiva_home() if meiva_home is None else meiva_home,
            identity=AgentIdentity(
                agent_id=agent_id, owns_loop=owns_loop, actor=actor, lease=lease
            ),
            harness=harness,
            original_incarnation=incarnation,
            machine=machine if machine is not None else (None if bound is None else bound.machine),
            clients=clients
            if clients is not None
            else (bound.clients if bound else snapshot_clients()),
            clock_factory=(
                clock_factory
                if clock_factory is not None
                else (None if bound is None else bound.clock_factory)
            ),
            rng=SystemRandom() if bound is None or bound.rng is None else bound.rng,
            user_home=Path.home(),
            environ=os.environ if bound is None or bound.environ is None else bound.environ,
        )
    )


def pin_no_identity() -> None:
    process_context.unbind_context()


def exec_context(
    agent_id: int | None,
    *,
    actor: str | None = None,
    incarnation: RuntimeIncarnation | None = None,
    resources: HostedTurnResources | None = None,
) -> MeivaContext:
    config = snapshot_process_config()
    machine = ConfiguredMachineIdentity(config)
    return MeivaContext(
        meiva_home=resolve_meiva_home(),
        identity=AgentIdentity(agent_id=agent_id, owns_loop=True, actor=actor),
        original_incarnation=incarnation,
        machine=machine,
        hosted_resources=resources,
        clients=derived_clients(config, machine),
        clock_factory=lambda: Clock(clock_config_from_boot(config), timers=SYSTEM_TIMERS),
        user_home=Path.home(),
        environ=os.environ,
    )


# meiva:note
# The launch block of a test exec request: a named node, no collector, and the agent's settings.
def exec_launch(
    settings: dict[str, object] | None = None, *, otlp_endpoint: str | None = None
) -> ExecLaunch:
    return ExecLaunch(machine="test-node", otlp_endpoint=otlp_endpoint, settings=settings or {})
