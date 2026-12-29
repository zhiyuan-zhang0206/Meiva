from __future__ import annotations

from collections.abc import Iterator

import pytest

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from meiva.sdk_surface.context import settings
from meiva.sdk_surface.context.installation.state import NO_SURFACE
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.clients import ClientSet
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.sdk_surface.lifecycle import install


@pytest.fixture
def clock_scope() -> Iterator[None]:
    prior_context = process_context.unbind_context()
    prior = install.uninstall()
    try:
        yield
    finally:
        install.uninstall()
        if prior is not None:
            install.install(
                NO_SURFACE,
                catalog=prior.catalog,
                provider_keys=prior.provider_keys,
                authority=prior.authority,
                clock=prior.clock,
            )
        if prior_context is not None:
            process_context.bind_context(prior_context)


def _clock(timezone: str) -> Clock:
    config = ClockConfig(timezone=timezone, authoritative_timezone=timezone)
    return Clock(config, timers=SYSTEM_TIMERS)


def test_bound_sdk_clock_uses_context_without_borrowing_installation(clock_scope: None) -> None:
    install.install(
        NO_SURFACE,
        clock=_clock("Asia/Shanghai"),
    )
    context_clock = _clock("UTC")
    process_context.bind_context(
        MeivaContext(clients=ClientSet(), clock_factory=lambda: context_clock)
    )
    try:
        assert settings.clock() is context_clock
    finally:
        process_context.unbind_context()
