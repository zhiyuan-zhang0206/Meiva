# meiva:note
# `EventBus`: the in-process live-events channel handle.
#
# Components take an `EventBus`, never a transport detail. The browser streams events straight
# from the host runtime, so the bus is a small in-memory pub/sub: each subscriber owns an
# `asyncio.Queue[str]` that `publish_best_effort*` fills without ever blocking the publisher.

from __future__ import annotations

import asyncio
import contextlib
import json
import random
from collections.abc import Generator, Mapping
from dataclasses import dataclass

from base.clock import Timers
from base.config import ConfigBoot


@dataclass(frozen=True)
class EventBusConfig:
    """What the live-events bus reads: the channel name and the per-publish time budget."""

    # The one channel every live lifecycle / UI event is published on.
    events_channel: str = "meiva:events"
    # How long one best-effort publish attempt may take before it is abandoned.
    publish_attempt_timeout_s: float = 2.0

    def __post_init__(self) -> None:
        if self.publish_attempt_timeout_s <= 0:
            raise ValueError(
                "publish_attempt_timeout_s must be positive: a publish would always time out"
            )


def event_bus_config_from_settings() -> EventBusConfig:
    return EventBusConfig()


def event_bus_config_from_config(boot: ConfigBoot) -> EventBusConfig:
    del boot
    return EventBusConfig()


class EventBus:
    """In-memory fan-out of serialized live events to the current subscribers."""

    def __init__(
        self,
        config: EventBusConfig | None = None,
        *,
        rng: random.Random | None = None,
        timers: Timers | None = None,
    ) -> None:
        del rng, timers
        self._config = config or EventBusConfig()
        self._subscribers: set[asyncio.Queue[str]] = set()

    @classmethod
    def from_settings(
        cls, *, rng: random.Random | None = None, timers: Timers | None = None
    ) -> EventBus:
        return cls(event_bus_config_from_settings(), rng=rng, timers=timers)

    @property
    def channel(self) -> str:
        """The channel live lifecycle and UI events are published on."""
        return self._config.events_channel

    @contextlib.contextmanager
    def subscribe(self) -> Generator[asyncio.Queue[str]]:
        """Receive every event published while the context is open."""
        queue: asyncio.Queue[str] = asyncio.Queue()
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def _fan_out(self, payload: Mapping[str, object] | str) -> bool:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        for queue in tuple(self._subscribers):
            queue.put_nowait(text)
        return True

    async def publish_best_effort(
        self, payload: Mapping[str, object] | str, *, kind: str = "event"
    ) -> bool:
        del kind
        return self._fan_out(payload)

    def publish_best_effort_sync(
        self, payload: Mapping[str, object] | str, *, kind: str = "event"
    ) -> bool:
        del kind
        return self._fan_out(payload)

    async def aclose(self) -> None:
        """Nothing to release; kept so owners can close every handle uniformly."""
