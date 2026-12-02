from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from services.agent_runner.agent_host.scheduling.record_recovery.files import SourceStamp, probe
from services.agent_runner.agent_host.scheduling.record_recovery.mid_turn import (
    MidTurnPassResult,
    MidTurnRecovery,
    MidTurnRecoveryPolicy,
)


class _GatedTimers:
    def __init__(self) -> None:
        self._now = 0.0
        self.sleeps: list[float] = []
        self._gate = asyncio.Event()
        self._waiting = asyncio.Event()

    def monotonic(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._now += seconds

    async def release_sleep(self) -> float:
        await self._waiting.wait()
        delay = self.sleeps[-1]
        self._now += delay
        self._waiting.clear()
        self._gate.set()
        await asyncio.sleep(0)
        return delay

    async def asleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._gate.clear()
        self._waiting.set()
        await self._gate.wait()


async def _wait_until(predicate: Callable[[], bool], *, timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("timed out waiting for mid-turn recovery condition")
        await asyncio.sleep(0.02)


async def test_mid_turn_stat_fast_path_and_adaptive_backoff(tmp_path: Path) -> None:
    record = tmp_path / "large.jsonl"
    _ = record.write_bytes(b'{"a":1}\n')
    timers = _GatedTimers()
    calls: list[bool] = []
    simulated_duration = 0.0

    async def fake_pass(*, check_launch: bool) -> MidTurnPassResult:
        calls.append(check_launch)
        timers.advance(simulated_duration)
        stamp: SourceStamp | None = probe(record)
        return MidTurnPassResult(
            keep_watching=True,
            observed_stamps=((record, stamp),),
            launch_pending=False,
            retry_needed=False,
            worked=True,
        )

    policy = MidTurnRecoveryPolicy(
        min_interval_s=1.5, max_interval_s=10.0, backoff_factor=4.0, debounce_s=0.25
    )
    runner = MidTurnRecovery(fake_pass, timers=timers, policy=policy)

    async with runner.active():
        assert await timers.release_sleep() == 1.5
        await _wait_until(lambda: len(calls) == 1)
        assert calls == [True]

        assert await timers.release_sleep() == 1.5
        assert await timers.release_sleep() == 1.5
        assert len(calls) == 1

        simulated_duration = 0.8
        with record.open("ab") as handle:
            _ = handle.write(b'{"a":2}\n')
        runner.notify()
        assert await timers.release_sleep() == 0.25
        await _wait_until(lambda: len(calls) == 2)
        assert calls == [True, False]

        simulated_duration = 5.0
        with record.open("ab") as handle:
            _ = handle.write(b'{"a":3}\n')
        runner.notify()
        assert await timers.release_sleep() == pytest.approx(3.2)
        await _wait_until(lambda: len(calls) == 3)

        assert await timers.release_sleep() == 10.0

    assert policy.cooldown_for(5.0) == 10.0
