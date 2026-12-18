"""An authentication refusal before any model step is a retryable failure, not an uncertain turn."""

from __future__ import annotations

from datetime import UTC, datetime

from base.lm.harness.events import RateLimitObserved, TurnCompleted, Usage
from services.agent_runner.agent_host.invocation.provider.foreground import (
    ObservedHostTurn,
    host_outcome,
)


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
    return host_outcome(terminal, "s", ObservedHostTurn(), agy=False).status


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


def test_claude_sdk_rejection_and_terminal_errors_keep_quota_distinct() -> None:
    reset = datetime(2026, 12, 19, tzinfo=UTC)
    rejected = RateLimitObserved("rejected", None, int(reset.timestamp()), "five_hour", "t", "s")
    observed = ObservedHostTurn(rejected_limit=rejected)
    terminal = _terminal(error_code=None, errors=("You've hit your limit · resets Dec 19",))
    outcome = host_outcome(terminal, "s", observed, agy=False)
    assert outcome.status == "quota_exhausted" and outcome.quota is not None
    assert outcome.quota.resets_at == reset
    assert _status(_terminal(error_code="rate_limit", api_error_status=429)) == "quota_exhausted"
    assert _status(_terminal(error_code=None, text="You've hit your limit")) == "unknown"
