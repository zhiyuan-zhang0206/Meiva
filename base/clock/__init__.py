# meiva:link base/clock/README.md
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class ClockConfig:
    timezone: str
    authoritative_timezone: str | None


class Timers(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...

    def asleep(self, seconds: float) -> Coroutine[object, object, None]: ...


class _SystemTimers:
    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def asleep(self, seconds: float) -> Coroutine[object, object, None]:
        return asyncio.sleep(seconds)


SYSTEM_TIMERS: Timers = _SystemTimers()


# meiva:note
# An instant on a `Timers` clock, carried with the timers that measure it.
#
# A bounded wait needs two facts: the moment it ends, and the clock that says how much time is
# left. Pairing them keeps one value in the signature instead of a bare float whose readings come
# from somewhere the callee cannot see, so the caller that owns the clock hands it down once and a
# test drives the wait with `ManualTimers`.
@dataclass(frozen=True)
class Deadline:
    # meiva:note
    # The instant the wait ends, on the same `timers` (`timers.monotonic()` scale, never a wall
    # clock: only differences between monotonic readings carry meaning).
    at: float
    timers: Timers

    # meiva:note
    # The deadline `seconds` from now on `timers`.
    @classmethod
    def after(cls, timers: Timers, seconds: float) -> Deadline:
        return cls(at=timers.monotonic() + seconds, timers=timers)

    # meiva:note
    # Seconds left, or None once the deadline is reached or passed.
    def left(self) -> float | None:
        left = self.at - self.timers.monotonic()
        return left if left > 0 else None


def utc_now() -> datetime:
    return datetime.now(UTC)


# meiva:note
# The bracketed message timestamp of `moment` in the IANA zone `timezone`, always with the
# abbreviated weekday. A zone name that names no zone raises `ZoneInfoNotFoundError`.
def format_message_timestamp(moment: datetime, *, timezone: str) -> str:
    local = moment.astimezone(ZoneInfo(timezone))
    return local.strftime("[%Y-%m-%d %a %H:%M:%S]")


class Clock:
    def __init__(
        self,
        config: ClockConfig,
        *,
        timers: Timers,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._config = config
        self._timers = timers
        self._now = now

    @property
    def timezone(self) -> str:
        return self._config.timezone

    @property
    def authoritative_timezone(self) -> str | None:
        return self._config.authoritative_timezone

    def now(self) -> datetime:
        return self._now()

    # meiva:note
    # The timers this clock measures waits with, so a component that was handed a `Clock` spends
    # its waits on the same source that produced `now()` instead of reaching for `SYSTEM_TIMERS`.
    @property
    def timers(self) -> Timers:
        return self._timers

    def zone(self) -> ZoneInfo | None:
        name = self._config.authoritative_timezone
        if name is None:
            return None
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return None

    def explicit_zone(self) -> ZoneInfo:
        return ZoneInfo(self._config.timezone)

    def format_timestamp(self, dt: datetime) -> str:
        return format_message_timestamp(dt, timezone=self._config.timezone)

    def now_timestamp(self) -> str:
        return self.format_timestamp(self.now())

    def monotonic(self) -> float:
        return self._timers.monotonic()

    def sleep(self, seconds: float) -> None:
        self._timers.sleep(seconds)

    def asleep(self, seconds: float) -> Coroutine[object, object, None]:
        return self._timers.asleep(seconds)
