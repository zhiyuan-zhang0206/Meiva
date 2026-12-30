# meiva:note
# Which failed turns retire the harness session, and how an error summary is bounded.
# meiva:link base/lm/harness/docs/harness.md

from __future__ import annotations

from base.api_contracts.harness.arp.events import TurnCompleted, Usage
from base.lm.harness.faults import (
    session_recycle_reason,
)


def turn(
    *,
    text: str = "",
    subtype: str = "success",
    stop_reason: str | None = None,
    api_error_status: int | None = None,
    errors: tuple[str, ...] = (),
    error_code: str | None = None,
    is_error: bool = True,
    interrupted: bool = False,
) -> TurnCompleted:
    return TurnCompleted(
        turn_id="turn-1",
        session_id=None,
        text=text,
        usage=Usage(input_tokens=1, output_tokens=1),
        cost_usd=None,
        cumulative_cost_usd=None,
        permission_denials=(),
        num_turns=1,
        duration_ms=0,
        subtype=subtype,
        is_error=is_error,
        interrupted=interrupted,
        stop_reason=stop_reason,
        api_error_status=api_error_status,
        errors=errors,
        error_code=error_code,
    )


def _recycles(candidate: TurnCompleted) -> bool:
    return session_recycle_reason(candidate) is not None


def test_session_recycle_positive_and_negative_controls() -> None:
    assert _recycles(turn(error_code="authentication_failed")) is True
    assert session_recycle_reason(turn(error_code="authentication_failed")) == (
        "session authentication failed"
    )
    assert _recycles(turn(api_error_status=401)) is True
    assert (
        _recycles(turn(errors=("Failed to authenticate: this login reached its time limit",)))
        is True
    )

    assert (
        _recycles(
            turn(
                is_error=False,
                text="authentication_failed and claude auth login were discussed",
                error_code="authentication_failed",
            )
        )
        is False
    )
    assert _recycles(turn(interrupted=True, error_code="authentication_failed")) is False
    assert _recycles(turn(subtype="error_during_execution", text="Failed to authenticate")) is False
    assert _recycles(turn(api_error_status=400, error_code="invalid_request")) is False
    assert _recycles(turn(error_code="rate_limit")) is False


BLOCKED = "Please run /login · API Error: 403 Request not allowed"


def test_a_403_the_edge_refused_before_the_api_is_a_blocked_request_not_an_auth_failure() -> None:
    blocked = turn(api_error_status=403, error_code="authentication_failed", errors=(BLOCKED,))

    assert session_recycle_reason(blocked) is None
    assert not _recycles(blocked)


def test_a_403_with_the_apis_own_reason_stays_a_fatal_permission_failure() -> None:
    forbidden = turn(
        api_error_status=403,
        error_code="authentication_failed",
        errors=("API Error: 403 Your organization does not have access to this model",),
    )

    assert session_recycle_reason(forbidden) == "session authentication failed"
