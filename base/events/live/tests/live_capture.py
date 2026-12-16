# meiva:note
# The live-view events a test published, read back from the in-memory `EventBus`: a real
# `AgentEventPublisher` publishing on the test's bus and a subscription opened before the first
# event. A test hands `live_events.publisher` to the code under test and asserts the events that
# arrived, in publish order. `recorded_events` is the synchronous form for code that publishes
# through the bus itself.

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Generator
from contextlib import contextmanager
from typing import Any

import pytest_asyncio

from base.events.live.bus import EventBus
from base.events.live.projection import EVENT_ADAPTER
from base.events.live.publisher import AgentEventPublisher
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

__all__ = [
    "LiveEvents",
    "idle_publisher",
    "live_events",
    "recorded_events",
]

_ARRIVAL_TIMEOUT_S = 5.0


class LiveEvents:
    def __init__(self, publisher: AgentEventPublisher, queue: asyncio.Queue[str]) -> None:
        self.publisher = publisher
        self._queue = queue

    async def payloads(self) -> list[str]:
        # meiva:note
        # Everything published since the previous call. A marker emitted behind the events
        # travels the same FIFO publisher, so its arrival proves every earlier event has arrived.
        marker = f"flush-{uuid.uuid4()}"
        self.publisher.emit(marker)
        arrived: list[str] = []
        while True:
            try:
                data = await asyncio.wait_for(self._queue.get(), timeout=_ARRIVAL_TIMEOUT_S)
            except TimeoutError:
                raise AssertionError(
                    f"live events did not arrive within {_ARRIVAL_TIMEOUT_S}s"
                ) from None
            if data == marker:
                return arrived
            arrived.append(data)

    async def events(self) -> list[dict[str, Any]]:
        return [json.loads(payload) for payload in await self.payloads()]

    # meiva:note
    # `events()` with every event a dict whose values are `object`, so a test narrows what it reads.
    async def object_events(self) -> list[dict[str, object]]:
        decoded = [object_of(json.loads, payload) for payload in await self.payloads()]
        events = [event for event in decoded if is_object_dict(event)]
        assert len(events) == len(decoded), "a live event was not a JSON object"
        return events

    async def roles(self) -> list[str]:
        return [event["role"] for event in await self.events()]

    async def typed(self) -> list[Any]:
        return [EVENT_ADAPTER.validate_json(payload) for payload in await self.payloads()]

    async def of_type[EventT](self, kind: type[EventT]) -> list[EventT]:
        return [event for event in await self.typed() if isinstance(event, kind)]


@pytest_asyncio.fixture
async def live_events(event_bus: EventBus) -> AsyncIterator[LiveEvents]:
    # meiva:note
    # The publisher runs under a task group the fixture enters itself, as a hosted service does,
    # and the subscription is open before the first event can be published.
    tasks = asyncio.TaskGroup()
    await tasks.__aenter__()
    publisher = AgentEventPublisher(event_bus, agent_id=0)
    try:
        with event_bus.subscribe() as queue:
            await publisher.start(tasks)
            yield LiveEvents(publisher, queue)
    finally:
        await publisher.aclose()
        await tasks.__aexit__(None, None, None)


# meiva:note
# A real publisher nobody started: its emits wait in the queue and reach no subscriber, for
# tests whose subject is not the events the code under test publishes.
def idle_publisher() -> AgentEventPublisher:
    return AgentEventPublisher(EventBus(), agent_id=0)


# meiva:note
# The live events a synchronous operation published on `bus`: a subscription opened before the
# operation collects what arrived by the time the block ends.
@contextmanager
def recorded_events(bus: EventBus) -> Generator[list[dict[str, Any]]]:
    received: list[dict[str, Any]] = []
    with bus.subscribe() as queue:
        yield received
        while not queue.empty():
            received.append(json.loads(queue.get_nowait()))
