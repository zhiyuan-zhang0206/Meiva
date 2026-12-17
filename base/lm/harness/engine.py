from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from base.lm.harness.events import TurnCompleted, Usage


# meiva:note
# What one harness turn produced, in the terms the graph already accounts for: the
# reply text, the provider usage the turn reported, and the turn boundary that
# closed it. It is built from the turn's `TurnCompleted` and the text streamed during it.
# meiva:link base/lm/harness/docs/harness.md
@dataclass(frozen=True, slots=True)
class HarnessTurn:
    turn_id: str
    text: str
    usage: Usage
    cost_usd: float | None
    subtype: str
    is_error: bool
    interrupted: bool
    stop_reason: str | None = None
    num_turns: int = 1
    steps: tuple[Usage, ...] = ()
    # meiva:note
    # What the provider said went wrong, when it said more than a subtype. `api_error_status` is the
    # HTTP status of a failed API call the result reports as `is_error` with `subtype="success"`
    # (the SDK documents that shape), and `errors` is what the CLI declares about the failure: its
    # own list, or the provider's sentence a failed API call carries in `result`. Both are read only
    # to build a fault message, and `errors` is that message's only source of detail; a turn that
    # succeeded carries neither.
    api_error_status: int | None = None
    errors: tuple[str, ...] = ()
    error_code: str | None = None
    usage_uncertain: bool = False
    session_id: str | None = None
    generation: int = 0


def completed_turn(event: TurnCompleted, streamed: str) -> HarnessTurn:
    return HarnessTurn(
        turn_id=event.turn_id,
        text=event.text or streamed,
        usage=event.usage,
        cost_usd=event.cost_usd,
        subtype=event.subtype,
        is_error=event.is_error,
        interrupted=event.interrupted,
        stop_reason=event.stop_reason,
        num_turns=max(event.num_turns, 1),
        steps=event.steps,
        api_error_status=event.api_error_status,
        errors=event.errors,
        error_code=event.error_code,
        usage_uncertain=event.usage_uncertain,
        session_id=event.session_id,
        generation=event.generation,
    )


@dataclass(frozen=True, slots=True)
class CredentialAuthority:
    revision: Callable[[], Awaitable[str | None]]
    verify: Callable[[str | None], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class ForegroundStallProof:
    session_id: str
    generation: int
    turn_id: str
    accepted_input_watermark: int
    observed_monotonic: float
    expires_monotonic: float
