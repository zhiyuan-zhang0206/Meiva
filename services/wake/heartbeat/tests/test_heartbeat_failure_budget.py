from __future__ import annotations

import asyncio
from collections.abc import Awaitable

import psycopg
import pytest

from base.clock import Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.daemon.loop_health import LoopProgress
from base.daemon.round_loop import CONSECUTIVE_ROUND_FAILURE_LIMIT, RoundFailureLimitError
from services.wake.heartbeat import loops


class _Script:
    def __init__(self, outcomes: list[BaseException | None]) -> None:
        self.outcomes = outcomes
        self.rounds = 0

    def advance(self) -> None:
        if self.rounds == len(self.outcomes):
            raise asyncio.CancelledError
        outcome = self.outcomes[self.rounds]
        self.rounds += 1
        if outcome is not None:
            raise outcome


class _Liveness:
    def __init__(self, script: _Script) -> None:
        self._script = script

    async def run_round(self) -> None:
        self._script.advance()


def _drive(script: _Script) -> Awaitable[None]:
    timers = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC", False), timers=timers, now=timers.now)
    progress = LoopProgress("liveness", 60.0, clock=clock)
    return loops.liveness_loop(_Liveness(script), progress, timers=clock)


async def test_consecutive_failed_rounds_end_the_loop() -> None:
    limit = CONSECUTIVE_ROUND_FAILURE_LIMIT
    script = _Script([RuntimeError("boom")] * (limit + 3))
    with pytest.raises(RoundFailureLimitError):
        await _drive(script)
    assert script.rounds == limit, "the loop must stop at the limit, not keep retrying"


async def test_a_completed_round_and_a_db_outage_do_not_exhaust_the_budget() -> None:
    limit = CONSECUTIVE_ROUND_FAILURE_LIMIT
    boom = RuntimeError("boom")
    outcomes: list[BaseException | None] = [boom] * (limit - 1)
    outcomes += [None]
    outcomes += [psycopg.OperationalError("db down")] * limit
    outcomes += [boom] * (limit - 1)
    script = _Script(outcomes)
    with pytest.raises(asyncio.CancelledError):
        await _drive(script)
    assert script.rounds == len(outcomes)
