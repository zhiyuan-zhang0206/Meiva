# meiva:note
# The pure decisions of a fatal LLM failure: which circuit reason a permanent provider
# rejection maps to and whether an open breaker already covers a reason. `runloop.py` reads the checkpoint, runs the effects and
# writes the update.

from __future__ import annotations

from agent.state_channels import (
    CIRCUIT_REASON_AUTH,
    CIRCUIT_REASON_BAD_REQUEST,
    CIRCUIT_REASON_BILLING,
    CIRCUIT_REASON_CONTEXT_OVERFLOW,
    CIRCUIT_REASON_FORBIDDEN,
    CIRCUIT_REASON_MODEL_NOT_FOUND,
    CIRCUIT_REASON_PERMANENT,
    CIRCUIT_REASON_SCHEMA,
    CircuitState,
)

_REASON_BY_STATUS = {
    401: CIRCUIT_REASON_AUTH,
    402: CIRCUIT_REASON_BILLING,
    403: CIRCUIT_REASON_FORBIDDEN,
    404: CIRCUIT_REASON_MODEL_NOT_FOUND,
    422: CIRCUIT_REASON_SCHEMA,
    400: CIRCUIT_REASON_BAD_REQUEST,
}


# meiva:note
# Map a permanent provider rejection to its circuit-breaker reason. Reasons classify the
# required user action; every permanent rejection suppresses background wakes until corrected.
def circuit_reason(*, status: int | None, context_overflow: bool) -> str:
    if context_overflow:
        return CIRCUIT_REASON_CONTEXT_OVERFLOW
    if status is None:
        return CIRCUIT_REASON_PERMANENT
    return _REASON_BY_STATUS.get(status, CIRCUIT_REASON_PERMANENT)


# meiva:note
# Whether the checkpoint's breaker is already open for the same reason, so a repeated failed
# wake neither reopens it nor repeats the open event. No state at all means not open.
def breaker_already_open(circuit: CircuitState | None, reason: str) -> bool:
    return circuit is not None and circuit.open and circuit.reason == reason
