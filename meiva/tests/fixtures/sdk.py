# meiva:link meiva/tests/fixtures/docs/sdk-composition.md

import os
from collections.abc import Iterator
from pathlib import Path
from random import SystemRandom
from types import ModuleType

import pytest

import meiva
from base.api_contracts.runtime.machine_identity import MachineIdentityReader
from base.clock.system_zone import system_clock
from base.cluster.tests.machine_identity import machine_identity as machine_identity
from base.paths.home import resolve_meiva_home
from base.tests.agent_identity import fixture_identity
from meiva.sdk_surface.context.installation.state import installed
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.sdk_surface.lifecycle.members import call_counting
from meiva.tests.fixtures.sdk_clients import default_clients

__all__ = ["sdk_call_counting", "sdk_environment", "sdk_identity"]


@pytest.fixture
def sdk_environment(machine_identity: MachineIdentityReader) -> Iterator[MeivaContext]:
    """Own one SDK root for this test; repinning borrows its clients and machine.

    The prepared configuration remains independent of the test's bare home.
    Identity and call-counting guards finish before these clients are closed.
    """
    try:
        previous = meiva.context
    except AttributeError:
        previous = None
    context = MeivaContext(
        identity=fixture_identity(1),
        clients=default_clients(),
        host_identity=machine_identity,
        clock_factory=lambda: system_clock(os.environ),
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
def sdk_call_counting(sdk_environment: MeivaContext) -> Iterator[None]:
    """Remove only the installation's recorded outermost usage recorders."""
    yield
    current = installed()
    if current is not None and current.counted:
        call_counting.uninstall(current.counted)
