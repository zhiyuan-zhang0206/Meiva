from __future__ import annotations

from dataclasses import replace

from base.api_contracts.harness.arp.events import Usage
from base.lm.harness.claude.mapping import AssistantError, ResultFields
from base.lm.harness.claude.settle import settle_result

USAGE = Usage(
    input_tokens=4,
    output_tokens=138,
    cache_creation_input_tokens=0,
    cache_read_input_tokens=2738,
)


REPORTED = ResultFields(
    session_id="sess-result",
    subtype="success",
    is_error=False,
    stop_reason="end_turn",
    num_turns=1,
    duration_ms=1200,
    usage=USAGE,
    total_cost_usd=0.75,
    result_text="the result's own text",
    permission_denials=("Bash",),
    api_error_status=None,
    errors=(),
    origin_kind="human",
    interrupted=False,
)


def fields(**overrides: object) -> ResultFields:
    return replace(REPORTED, **overrides)


def test_a_result_reports_native_diagnostics() -> None:
    completed = settle_result(
        fields(num_turns=3),
        turn_id="turn-7",
        session_id="sess-init",
        assistant_errors=(),
        cost_before=0.5,
    )

    assert completed.text == "the result's own text"
    assert completed.turn_id == "turn-7"
    assert completed.num_turns == 3
    assert completed.usage == USAGE
    assert completed.cumulative_cost_usd == 0.75
    assert completed.cost_usd == 0.25


def test_a_result_that_names_a_session_replaces_the_one_the_init_reported() -> None:
    named = settle_result(
        fields(),
        turn_id="turn-7",
        session_id="sess-init",
        assistant_errors=(),
        cost_before=0.0,
    )
    anonymous = settle_result(
        fields(session_id=None),
        turn_id="turn-7",
        session_id="sess-init",
        assistant_errors=(),
        cost_before=0.0,
    )

    assert named.session_id == "sess-result"
    assert anonymous.session_id == "sess-init"


def test_failed_result_with_empty_errors_inherits_synthetic_assistant_error_detail() -> None:
    auth_text = (
        "Failed to authenticate: this login reached its time limit and cannot be renewed. "
        "Run `claude auth login` to sign in again."
    )
    settlement = settle_result(
        fields(
            is_error=True,
            subtype="success",
            stop_reason="stop_sequence",
            result_text=None,
            errors=(),
            api_error_status=None,
        ),
        turn_id="turn-7",
        assistant_errors=(
            AssistantError(
                error="authentication_failed",
                text=auth_text,
                api_error_status=None,
            ),
        ),
        session_id="sess-init",
        cost_before=0.0,
    )

    assert settlement.is_error is True
    assert settlement.error_code == "authentication_failed"
    assert settlement.errors == (auth_text,)
    assert settlement.text == ""


def test_assistant_error_promotes_non_error_result_unless_interrupted() -> None:
    promoted = settle_result(
        fields(is_error=False, errors=()),
        turn_id="turn-7",
        assistant_errors=(
            AssistantError(
                error="authentication_failed",
                text="Failed to authenticate: session expired",
                api_error_status=401,
            ),
        ),
        session_id="sess-init",
        cost_before=0.0,
    )
    interrupted = settle_result(
        fields(is_error=False, interrupted=True, errors=()),
        turn_id="turn-7",
        assistant_errors=(
            AssistantError(
                error="authentication_failed",
                text="Failed to authenticate: session expired",
                api_error_status=401,
            ),
        ),
        session_id="sess-init",
        cost_before=0.0,
    )

    assert promoted.is_error is True
    assert promoted.error_code == "authentication_failed"
    assert promoted.errors == ("Failed to authenticate: session expired",)
    assert promoted.api_error_status == 401
    assert interrupted.is_error is False
    assert interrupted.error_code is None
    assert interrupted.errors == ()
