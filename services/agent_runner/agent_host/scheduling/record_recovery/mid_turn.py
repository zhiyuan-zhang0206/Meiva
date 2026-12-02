# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from base.clock import Timers
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    SourceStamp,
    SourceUnprovenError,
    probe,
)


@dataclass(frozen=True, slots=True)
class MidTurnRecoveryPolicy:
    min_interval_s: float = 1.5
    max_interval_s: float = 10.0
    backoff_factor: float = 4.0
    debounce_s: float = 0.25

    def __post_init__(self) -> None:
        if self.min_interval_s <= 0 or self.max_interval_s < self.min_interval_s:
            raise ValueError("invalid mid-turn recovery interval bounds")
        if self.backoff_factor < 0 or self.debounce_s < 0:
            raise ValueError("invalid mid-turn recovery backoff or debounce")

    def cooldown_for(self, elapsed_s: float) -> float:
        return min(self.max_interval_s, max(self.min_interval_s, elapsed_s * self.backoff_factor))


@dataclass(frozen=True, slots=True)
class MidTurnPassResult:
    keep_watching: bool
    observed_stamps: tuple[tuple[Path, SourceStamp | None], ...] = ()
    launch_pending: bool = False
    retry_needed: bool = False
    worked: bool = False


class MidTurnPass(Protocol):
    async def __call__(self, *, check_launch: bool) -> MidTurnPassResult: ...


_DEFAULT_POLICY = MidTurnRecoveryPolicy()


class MidTurnRecovery:
    def __init__(
        self,
        run_pass: MidTurnPass,
        *,
        timers: Timers,
        policy: MidTurnRecoveryPolicy = _DEFAULT_POLICY,
    ) -> None:
        self._run_pass = run_pass
        self._timers = timers
        self._policy = policy
        self._wake = asyncio.Event()

    def notify(self) -> None:
        self._wake.set()

    @asynccontextmanager
    async def active(self) -> AsyncGenerator[None]:
        body_error: BaseException | None = None
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(self._loop(), name="mid-turn-record-recovery")
            try:
                yield
            except BaseException as exc:
                body_error = exc
            finally:
                _ = task.cancel()
        if body_error is not None:
            raise body_error

    async def _loop(self) -> None:
        cooldown_until = 0.0
        last_stamps: tuple[tuple[Path, SourceStamp | None], ...] = ()
        launch_pending = True
        retry_needed = True

        while True:
            wait_s = max(0.0, cooldown_until - self._timers.monotonic())
            if wait_s > 0:
                await self._timers.asleep(wait_s)
            else:
                woken = await _wait_or_notify(self._timers, self._wake, self._policy.min_interval_s)
                if woken and self._policy.debounce_s > 0:
                    await self._timers.asleep(self._policy.debounce_s)
            self._wake.clear()

            if (
                not retry_needed
                and not launch_pending
                and last_stamps
                and not await asyncio.to_thread(_any_stamp_changed, last_stamps)
            ):
                continue

            started = self._timers.monotonic()
            result = await self._run_pass(check_launch=launch_pending)
            elapsed = max(0.0, self._timers.monotonic() - started)

            if not result.keep_watching:
                return
            launch_pending = result.launch_pending
            retry_needed = result.retry_needed
            last_stamps = result.observed_stamps

            if result.worked or result.retry_needed:
                cooldown_until = self._timers.monotonic() + self._policy.cooldown_for(elapsed)
            else:
                cooldown_until = 0.0


def _any_stamp_changed(observed: tuple[tuple[Path, SourceStamp | None], ...]) -> bool:
    for path, previous in observed:
        try:
            current = probe(path)
        except (OSError, SourceUnprovenError):
            return True
        if current != previous:
            return True
    return False


async def _wait_or_notify(timers: Timers, wake: asyncio.Event, delay: float) -> bool:
    if delay <= 0:
        return wake.is_set()
    if wake.is_set():
        return True
    woken = False
    async with asyncio.TaskGroup() as tasks:
        sleep_task = tasks.create_task(timers.asleep(delay))
        wake_task = tasks.create_task(wake.wait())
        done, _ = await asyncio.wait((sleep_task, wake_task), return_when=asyncio.FIRST_COMPLETED)
        woken = wake_task in done
        _ = sleep_task.cancel()
        _ = wake_task.cancel()
    return woken
