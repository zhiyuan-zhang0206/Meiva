"""Shared Harness graph and exec-process fixtures."""

import os
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest

from base.clock.system_zone import system_clock
from base.paths.home import resolve_meiva_home
from base.tests.agent_identity import fixture_identity
from meiva_harness.context.turn.resources import HostedServiceResources, HostedTurnResources
from meiva_harness.context.turn.run import HarnessContext


@pytest.fixture
async def hosted_resources() -> AsyncGenerator[HostedTurnResources]:
    """An explicit test service owns watcher/completion results until fixture join."""
    service = HostedServiceResources()
    try:
        yield await service.turn()
    finally:
        await service.aclose()


def exec_context(
    agent_id: int | None,
    *,
    actor: str | None = None,
) -> HarnessContext:
    return HarnessContext(
        meiva_home=resolve_meiva_home(),
        identity=fixture_identity(agent_id, actor=actor),
        clock_factory=lambda: system_clock(os.environ),
        user_home=Path.home(),
    )
