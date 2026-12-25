"""Capture loguru output in tests (pytest's `caplog` only sees stdlib logging)."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import TypedDict, TypeGuard

import pytest

__all__ = ["LogRecord", "LogRecords", "loguru_records"]


class LogRecord(TypedDict):
    """The fields captured from a loguru record."""

    elapsed: object
    exception: object
    extra: dict[str, object]
    file: object
    function: str
    level: object
    line: int
    message: str
    module: str
    name: str | None
    process: object
    thread: object
    time: object


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


def _as_object_records(records: Sequence[Mapping[str, object]]) -> Sequence[Mapping[str, object]]:
    return records


# meiva:note
# A record's `extra`: loguru keys it by the keyword names of the log call.
def _is_extra(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def _level_name(level: object) -> object:
    return _object_of(getattr, level, "name", None)


def _copy_record(record: Mapping[str, object]) -> LogRecord:
    raw_extra = record.get("extra")
    extra = dict(raw_extra) if _is_extra(raw_extra) else {}
    return {
        "elapsed": record.get("elapsed"),
        "exception": record.get("exception"),
        "extra": extra,
        "file": record.get("file"),
        "function": str(record.get("function", "")),
        "level": record.get("level"),
        "line": line if isinstance((line := record.get("line")), int) else 0,
        "message": str(record.get("message", "")),
        "module": str(record.get("module", "")),
        "name": name if isinstance((name := record.get("name")), str) else None,
        "process": record.get("process"),
        "thread": record.get("thread"),
        "time": record.get("time"),
    }


class LogRecords(list[LogRecord]):
    """The loguru records emitted since the fixture was requested, in order.

    A plain list of loguru record dicts (`message`, `level`, `extra`, ...), so existing
    `any("x" in r["message"] for r in loguru_records)` assertions keep working; the two readers
    cover the common assertions. Keyword arguments of the log call (`logger.warning("m", event="x")`)
    arrive in `record["extra"]`, so a structured field is asserted directly."""

    def messages(self, level: str | None = None) -> list[str]:
        """The formatted message of every record, optionally only those of one level name."""
        found: list[str] = []
        for record in _as_object_records(self):
            if level is not None and _level_name(record.get("level")) != level:
                continue
            message = record["message"]
            found.append(message if isinstance(message, str) else str(message))
        return found

    # meiva:note
    # The `extra` mapping of every record, optionally only those logged with `event=<event>`,
    # at the level named `level` (as `messages` selects) and/or whose message contains `message`.
    def extras(
        self, *, event: str | None = None, level: str | None = None, message: str | None = None
    ) -> list[dict[str, object]]:
        found: list[dict[str, object]] = []
        for record in _as_object_records(self):
            extra = record.get("extra")
            if not _is_extra(extra):
                continue
            level_name = _level_name(record.get("level"))
            if (
                (level is None or level_name == level)
                and (event is None or extra.get("event") == event)
                and (message is None or message in str(record.get("message", "")))
            ):
                found.append(extra)
        return found

    def events(self, name: str) -> list[LogRecord]:
        """The records logged with `event=<name>` (the structured-event convention)."""
        matched_indices = [
            index
            for index, viewed in enumerate(_as_object_records(self))
            if _is_extra(extra := viewed.get("extra")) and extra.get("event") == name
        ]
        return [self[index] for index in matched_indices]


@pytest.fixture
def loguru_records() -> Iterator[LogRecords]:
    """Capture loguru output for tests. pytest's built-in caplog captures stdlib logging,
    loguru doesn't go through stdlib, requires separate bridging.

    Usage:
        def test_foo(loguru_records):
            do_something_that_logs()
            assert loguru_records.messages("WARNING") == ["expected"]
    """
    from loguru import logger as _logger

    captured = LogRecords()
    handler_id = _logger.add(lambda msg: captured.append(_copy_record(msg.record)), level="DEBUG")
    try:
        yield captured
    finally:
        _logger.remove(handler_id)
