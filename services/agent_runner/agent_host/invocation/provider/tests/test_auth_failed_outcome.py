"""An authentication refusal before any model step is a retryable failure, not an uncertain turn."""

from __future__ import annotations

from typing import cast

from base.api_contracts.status import HostTurnFailureCause
from base.lm.harness.events import TurnCompleted, Usage
from services.agent_runner.agent_host.invocation.provider.foreground import host_outcome


def _terminal(**overrides: object) -> TurnCompleted:
    fields: dict[str, object] = {
        "turn_id": "t",
        "session_id": "s",
        "text": "",
        "subtype": "success",
        "is_error": True,
        "interrupted": False,
        "stop_reason": None,
        "num_turns": 1,
        "duration_ms": 1,
        "usage": Usage(),
        "cost_usd": None,
        "cumulative_cost_usd": None,
        "permission_denials": (),
        "error_code": "authentication_failed",
    }
    fields.update(overrides)
    return TurnCompleted(**fields)  # type: ignore[arg-type]


def _status(terminal: TurnCompleted) -> str:
    return host_outcome(terminal, "s", cast("object", None), agy=False).status  # type: ignore[arg-type]


def test_error_code_authentication_failed_is_auth_failed() -> None:
    assert _status(_terminal()) == "auth_failed"


def test_login_time_limit_text_is_auth_failed() -> None:
    terminal = _terminal(error_code=None, errors=("Your login reached its time limit",))
    assert _status(terminal) == "auth_failed"


def test_http_401_is_auth_failed() -> None:
    assert _status(_terminal(error_code=None, api_error_status=401)) == "auth_failed"


def test_auth_failure_after_model_steps_stays_uncertain() -> None:
    assert _status(_terminal(steps=(Usage(input_tokens=1),))) == "unknown"


def test_other_errors_stay_uncertain() -> None:
    assert _status(_terminal(error_code=None, api_error_status=500)) == "unknown"


def _cause(terminal: TurnCompleted, *, agy: bool = False) -> HostTurnFailureCause | None:
    return host_outcome(terminal, "s", cast("object", None), agy=agy).error_cause  # type: ignore[arg-type]


def test_the_outcome_carries_the_provider_error_its_result_names() -> None:
    # The Claude OAuth expiry of 2026-12-17: a synthetic `authentication_failed` frame, then a
    # result with no model step; the CLI's sentence says the login reached its time limit.
    expired = _terminal(errors=("Failed to authenticate: this login reached its time limit",))
    assert _cause(expired) is HostTurnFailureCause.AUTH
    after_steps = _terminal(steps=(Usage(input_tokens=1),))
    assert (_status(after_steps), _cause(after_steps)) == ("unknown", HostTurnFailureCause.AUTH)
    limited = _terminal(error_code="rate_limit", api_error_status=429)
    assert (_status(limited), _cause(limited)) == ("unknown", HostTurnFailureCause.QUOTA)
    agy_quota = _terminal(
        error_code=None,
        stop_reason="error",
        errors=("Individual quota reached. Please upgrade your subscription.",),
    )
    assert _cause(agy_quota, agy=True) is HostTurnFailureCause.QUOTA
    assert _cause(_terminal(error_code=None, api_error_status=500)) is None
    # Only what the provider declares counts: reply text, an edge refusal before the API and an
    # interrupted turn name no cause.
    prose = _terminal(error_code=None, text="quota reached; run claude auth login")
    assert _cause(prose) is None
    blocked = _terminal(error_code=None, api_error_status=403, errors=("Request not allowed",))
    assert _cause(blocked) is None
    assert _cause(_terminal(interrupted=True, api_error_status=429)) is None
