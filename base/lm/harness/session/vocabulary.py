# meiva:note
# The session vocabulary every external harness adapter names, apart from the session that runs.
# `BaseHarnessSession` owns asyncio tasks, the child probe and the registry, so it stays in
# `base_session` (a shell). What a strict module may name is here: the clock and config protocols,
# the close error, and the stream sentinel. Nothing here reads anything, and nothing here is
# async: `ActiveTurn` holds an event, so it stays with the session that runs turns.
from __future__ import annotations

from collections.abc import Coroutine, Mapping
from datetime import datetime
from pathlib import Path
from typing import Protocol

__all__ = [
    "EVENT_STREAM_END",
    "InputsNotWrittenError",
    "ResumeIdentityMismatchError",
    "SessionClock",
    "SessionClosedError",
    "SessionConfig",
    "home_in",
]

EVENT_STREAM_END = object()


# meiva:note
# The home directory a harness session's environment names: the one place the answer comes from, so
# a test or another machine hands in a different one. An environment without it fails fast.
def home_in(environ: Mapping[str, str]) -> Path:
    home = environ.get("HOME")
    if not home:
        raise ValueError("the session environment names no HOME to find the harness's record under")
    return Path(home)


class SessionClosedError(RuntimeError):
    pass


class ResumeIdentityMismatchError(RuntimeError):
    """The provider answered a resume request with a different session id."""


class InputsNotWrittenError(SessionClosedError):
    def __init__(self, reason: str, keys: frozenset[str]) -> None:
        super().__init__(reason)
        self.keys = keys


class SessionClock(Protocol):
    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...

    def asleep(self, seconds: float) -> Coroutine[object, object, None]: ...


class SessionConfig(Protocol):
    @property
    def cwd(self) -> Path: ...

    @property
    def model(self) -> str | None: ...

    @property
    def cancel_settle_seconds(self) -> float: ...

    @property
    def max_buffered_events(self) -> int: ...
