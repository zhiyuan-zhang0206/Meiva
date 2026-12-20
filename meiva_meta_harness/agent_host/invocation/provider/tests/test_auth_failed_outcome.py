"""The adapter's authentication signal comes from declared provider error fields."""

from base.api_contracts.harness.arp.events import TurnCompleted, Usage
from meiva_meta_harness.harness.faults import session_recycle_reason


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


def test_error_code_authentication_failed_retires_a_session() -> None:
    assert session_recycle_reason(_terminal()) == "session authentication failed"


def test_login_time_limit_text_retires_a_session() -> None:
    terminal = _terminal(error_code=None, errors=("Your login reached its time limit",))
    assert session_recycle_reason(terminal) == "session authentication failed"


def test_http_401_retires_a_session() -> None:
    terminal = _terminal(error_code=None, api_error_status=401)
    assert session_recycle_reason(terminal) == "session authentication failed"


def test_generic_failure_and_assistant_text_do_not_report_authentication() -> None:
    terminal = _terminal(error_code=None, api_error_status=500, text="OAuth token has expired")
    assert session_recycle_reason(terminal) is None
