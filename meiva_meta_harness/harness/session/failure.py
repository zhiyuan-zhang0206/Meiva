import asyncio

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.harness.engine import HarnessTurn, completed_turn
from meiva_meta_harness.harness.events import (
    BridgeEvent,
    SessionClosed,
    SessionFailed,
    SessionFaulted,
    StreamEnd,
    TurnCompleted,
    TurnFaulted,
)
from meiva_meta_harness.harness.faults import fault_message, session_recycle_reason


class HarnessTurnFaultedError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        outcome: HarnessTurn | None = None,
        turn_id: str | None = None,
        retire_session: bool | None = None,
        retire_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.turn_id = turn_id if turn_id is not None else (outcome.turn_id if outcome else None)
        self.retire_session = (
            (outcome is None or retire_reason is not None)
            if retire_session is None
            else retire_session
        )
        self.retire_reason = (
            retire_reason
            if retire_reason is not None
            else ("session unavailable" if self.retire_session else None)
        )


class HarnessClosedError(RuntimeError):
    def __init__(self, message: str, *, stream_end: StreamEnd | None = None) -> None:
        super().__init__(message)
        self.stream_end = stream_end


class HarnessTurnStalledError(HarnessTurnFaultedError):
    def __init__(self, message: str, *, silent_seconds: float, stall_seconds: float) -> None:
        super().__init__(message, retire_session=True, retire_reason="turn stalled")
        self.silent_seconds = silent_seconds
        self.stall_seconds = stall_seconds


class HarnessSetupError(RuntimeError):
    pass


class HarnessNotDeliveredError(HarnessSetupError):
    def __init__(self, message: str, *, keys: frozenset[str] | None = None) -> None:
        super().__init__(message)
        self.keys = keys


class HarnessCompactError(RuntimeError):
    pass


class CompactWhileRunningError(HarnessCompactError):
    pass


# meiva:note
# The two facts one on-demand compaction waits on: the CLI confirmed the operation, and the
# session emitted `ContextCompacted`. Either side can fail it; only both successes wake `wait()`.
# meiva:link meiva_meta_harness/harness/docs/harness.md
class CompactCompletion:
    def __init__(self) -> None:
        self._done = asyncio.Event()
        self._changed = asyncio.Event()
        self._compacted = False
        self._confirmed = False
        self._error: HarnessCompactError | None = None

    @property
    def compacted(self) -> bool:
        return self._compacted

    @property
    def done(self) -> asyncio.Event:
        return self._done

    @property
    def changed(self) -> asyncio.Event:
        return self._changed

    @property
    def confirmed(self) -> bool:
        return self._confirmed

    def mark_compacted(self) -> None:
        self._compacted = True
        self._changed.set()
        self._settle()

    def mark_confirmed(self) -> None:
        self._confirmed = True
        self._changed.set()
        self._settle()

    def fail(self, message: str) -> None:
        if self._done.is_set():
            return
        self._error = HarnessCompactError(message)
        self._changed.set()
        self._done.set()

    def _settle(self) -> None:
        if self._compacted and self._confirmed and self._error is None:
            self._changed.set()
            self._done.set()

    def raise_if_failed(self) -> None:
        if self._error is not None:
            raise self._error


def fault_of_event(harness: Harness, event: BridgeEvent) -> Exception | None:
    if isinstance(event, TurnCompleted):
        if event.is_error and not event.interrupted:
            outcome = completed_turn(event, "")
            recycle_reason = session_recycle_reason(outcome)
            return HarnessTurnFaultedError(
                fault_message(harness.value, outcome),
                outcome=outcome,
                retire_session=recycle_reason is not None,
                retire_reason=recycle_reason,
            )
        return None
    if isinstance(event, TurnFaulted):
        return HarnessTurnFaultedError(event.error, turn_id=event.turn_id)
    if isinstance(event, SessionFailed):
        return HarnessClosedError(
            f"harness session failed: {event.error}", stream_end=event.stream_end
        )
    if isinstance(event, SessionClosed):
        return HarnessClosedError(f"harness session closed: {event.reason}")
    if isinstance(event, SessionFaulted):
        if event.turn_id is None:
            return HarnessClosedError(f"harness session failed: {event.error}")
        return HarnessTurnFaultedError(event.error)
    return None
