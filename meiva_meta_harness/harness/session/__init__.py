# meiva:note
# The harness session's vocabulary behind one door: an adapter's strict modules name the clock and
# config protocols, the two queue/close errors and the stream sentinel from here, and never reach
# `base_session`, which owns the running session and is a shell. `turn.py` holds what a finished
# turn produced and what the session has spent: the two values every adapter builds when a turn
# settles.
from __future__ import annotations

from base.native_process.background_work import (
    BackgroundItem,
    BackgroundKind,
    BackgroundWork,
    describe,
)
from meiva_meta_harness.harness.session.turn import SessionTotals
from meiva_meta_harness.harness.session.vocabulary import (
    EVENT_STREAM_END,
    InputsNotWrittenError,
    ResumeIdentityMismatchError,
    SessionClock,
    SessionClosedError,
    SessionConfig,
    home_in,
)

__all__ = [
    "EVENT_STREAM_END",
    "BackgroundItem",
    "BackgroundKind",
    "BackgroundWork",
    "InputsNotWrittenError",
    "ResumeIdentityMismatchError",
    "SessionClock",
    "SessionClosedError",
    "SessionConfig",
    "SessionTotals",
    "describe",
    "home_in",
]
