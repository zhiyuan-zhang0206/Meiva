# meiva:link meiva/tests/fixtures/docs/sdk-composition.md

import os
from collections.abc import Iterator
from pathlib import Path
from random import SystemRandom
from types import ModuleType

import pytest

import meiva
from base.agents.context import MeivaContext
from base.agents.context.identity import AgentIdentity
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.configuration import clock_config_from_boot
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config import ConfigBoot
from base.paths.home import resolve_meiva_home
from meiva.sdk_surface import metering, process_context
from meiva.sdk_surface.installation import installed
from meiva.tests.fixtures.config_clients import derived_clients

__all__ = ["sdk_environment", "sdk_identity", "sdk_metering"]


@pytest.fixture
def sdk_environment(
    process_config: ConfigBoot, machine_identity: MachineIdentityReader
) -> Iterator[MeivaContext]:
    """Own one SDK root for this test; repinning borrows its clients and machine.

    The prepared configuration remains independent of the test's bare home.
    Identity and metering guards finish before these clients are closed.
    """
    try:
        previous = meiva.context
    except AttributeError:
        previous = None
    context = MeivaContext(
        identity=AgentIdentity(agent_id=1, owns_loop=True),
        clients=derived_clients(process_config, machine_identity),
        machine=machine_identity,
        clock_factory=lambda: Clock(clock_config_from_boot(process_config), timers=SYSTEM_TIMERS),
        user_home=Path.home(),
        meiva_home=resolve_meiva_home(),
        environ=os.environ,
        rng=SystemRandom(),
    )
    process_context.bind_context(context)
    try:
        yield context
    finally:
        try:
            context.clients.close()
        finally:
            if previous is None:
                process_context.unbind_context()
            else:
                process_context.bind_context(previous)


@pytest.fixture
def sdk_identity(sdk_environment: MeivaContext) -> ModuleType:
    """Supply the real context slot to the global identity restoration window."""
    return meiva


@pytest.fixture
def sdk_metering(sdk_environment: MeivaContext) -> Iterator[None]:
    """Remove only the installation's recorded outermost usage recorders."""
    yield
    current = installed()
    if current is not None and current.metered:
        metering.uninstall(current.metered)
