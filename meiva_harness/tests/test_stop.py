"""The local stop authority turns frame interrupts and stall claims into Meiva Harness stop requests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from base.agents.messages.inbound import InterruptReason
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.agent.runtime.stop import LocalStopAuthority


def _authority() -> LocalStopAuthority:
    clock = Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)
    return LocalStopAuthority(agent_uuid(42), datetime(2026, 1, 1, tzinfo=UTC), clock)


async def test_interrupt_is_delivered_once_to_the_open_turn() -> None:
    authority = _authority()
    turn = await authority.authority.open_turn(1)
    authority.request_interrupt()
    request = await turn.poll_stop(None)
    assert request is not None
    assert (request.kind, request.reason, request.source) == (
        "interrupt",
        InterruptReason.USER,
        "user",
    )
    assert turn.accept_stop(request)
    assert not turn.accept_stop(request)
    assert await turn.poll_stop(None) is None


async def test_stall_claim_targets_only_the_active_turn() -> None:
    authority = _authority()
    _ = await authority.authority.open_turn(1)
    request = await authority.authority.claim_stall(1, 5.0)
    assert (request.kind, request.reason, request.source) == (
        "stall",
        InterruptReason.SYSTEM,
        "system:stall_guard",
    )
    assert request.deadline > authority.started_at
    with pytest.raises(ValueError, match="active turn"):
        _ = await authority.authority.claim_stall(2, 5.0)
    with pytest.raises(ValueError, match="positive timeout"):
        _ = await authority.authority.claim_stall(1, 0.0)
    await asyncio.sleep(0)
