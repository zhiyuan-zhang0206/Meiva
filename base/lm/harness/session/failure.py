from base.api_contracts.agent_contract import Harness
from base.lm.harness.engine import HarnessTurn, completed_turn
from base.lm.harness.events import (
    BridgeEvent,
    SessionClosed,
    SessionFailed,
    SessionFaulted,
    StreamEnd,
    TurnCompleted,
    TurnFaulted,
)
from base.lm.harness.faults import fault_message, session_recycle_reason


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
