"""Capture the events a test emits, through the real `emit`.

A test that wants to assert on an event requests `emitted_events` instead of replacing
`telemetry.emit`. The real emitter runs and writes its log record; a loguru sink registered for the
block keeps the records `emit` wrote, in order.
"""

from __future__ import annotations

from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import overload
from uuid import UUID

import loguru
import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping
from base.log import add_sink, logger

__all__ = [
    "CapturedEvent",
    "EmittedEvents",
    "FollowedAttributes",
    "capturing_events",
    "emitted_events",
]

_LEVELS: Mapping[str, str] = {
    "DEBUG": "debug",
    "INFO": "info",
    "WARNING": "warning",
    "ERROR": "error",
    "CRITICAL": "critical",
}


@dataclass(frozen=True)
class CapturedEvent:
    """One event as `emit` wrote it."""

    event_name: str
    category: str
    level: str
    source: str
    agent_id: UUID | None
    attributes: dict[str, object] = field(default_factory=dict[str, object])


def _captured(record: loguru.Record) -> CapturedEvent:
    extra = object_mapping(record["extra"])
    event_name = extra["event"]
    category = extra["event_category"]
    source = extra["event_source"]
    attributes = extra["event_attributes"]
    assert isinstance(event_name, str)
    assert isinstance(category, str)
    assert isinstance(source, str)
    assert is_object_dict(attributes)
    agent_id = extra.get("agent_id")
    return CapturedEvent(
        event_name=event_name,
        category=category,
        level=_LEVELS[record["level"].name],
        source=source,
        agent_id=UUID(str(agent_id)) if agent_id not in (None, "-") else None,
        attributes=dict(attributes),
    )


class FollowedAttributes(Sequence[dict[str, object]]):
    """The attributes of the events with one name, read from the capture at each use: it compares
    and indexes like a list that follows what the code under test emits."""

    def __init__(self, events: EmittedEvents, event_name: str) -> None:
        self._events = events
        self._event_name = event_name

    def _read(self) -> list[dict[str, object]]:
        return self._events.attributes(self._event_name)

    @overload
    def __getitem__(self, index: int) -> dict[str, object]: ...
    @overload
    def __getitem__(self, index: slice) -> list[dict[str, object]]: ...
    def __getitem__(self, index: int | slice) -> dict[str, object] | list[dict[str, object]]:
        return self._read()[index]

    def __len__(self) -> int:
        return len(self._read())

    def __eq__(self, other: object) -> bool:
        return self._read() == other

    __hash__ = None  # type: ignore[assignment]


class EmittedEvents:
    """The events emitted in this process since the capture began, in emit order."""

    def __init__(self, captured: list[CapturedEvent]) -> None:
        self._captured = captured

    def __iter__(self) -> Iterator[CapturedEvent]:
        return iter(list(self._captured))

    def __len__(self) -> int:
        return len(self._captured)

    def names(self) -> list[str]:
        """The `event_name` of every event, in emit order."""
        return [event.event_name for event in self._captured]

    def named(self, event_name: str) -> list[CapturedEvent]:
        """The events with this name, in emit order."""
        return [event for event in self._captured if event.event_name == event_name]

    def attributes(self, event_name: str) -> list[dict[str, object]]:
        """The `attributes` of every event with this name, in emit order."""
        return [event.attributes for event in self.named(event_name)]

    def following(self, event_name: str) -> FollowedAttributes:
        """The attributes of the events named `event_name`, as a view that is read at each use."""
        return FollowedAttributes(self, event_name)

    def clear(self) -> None:
        """Forget what was emitted so far (a later read sees only later events)."""
        self._captured.clear()


@contextmanager
def capturing_events() -> Generator[EmittedEvents]:
    """Keep the events this process emits while the block runs."""
    captured: list[CapturedEvent] = []

    def keep(message: loguru.Message) -> None:
        captured.append(_captured(message.record))

    def is_event(record: loguru.Record) -> bool:
        return "event_category" in record["extra"]

    sink = add_sink(keep, level="DEBUG", catch=False, filter=is_event)
    try:
        yield EmittedEvents(captured)
    finally:
        logger.remove(sink)


@pytest.fixture
def emitted_events() -> Iterator[EmittedEvents]:
    """The events this test emits, captured for the whole test (see `capturing_events`)."""
    with capturing_events() as events:
        yield events
