# meiva:note
# What a failed turn says about itself. Two failures shaped this file. A Claude result that
# reports a failed API call carries `is_error=True` with `subtype="success"`, the status in
# `api_error_status` and the provider's sentence in `result` (#6150): read from the wrong fields
# the 400 printed as `failed (success): stop_sequence`, and the provider's own sentence was
# dropped. Then an `agy` turn that reported a failure and said nothing about the cause printed
# the assistant's own reply as that cause (#6498), which pointed three readers at three
# different wrong places.
# meiva:link base/lm/harness/docs/harness.md

from __future__ import annotations

from base.lm.harness.engine import HarnessTurn
from base.lm.harness.events import Usage
from base.lm.harness.faults import (
    fault_is_quota_exhaustion,
    fault_is_request_blocked,
    fault_message,
    sanitize_error_text,
    session_recycle_reason,
)

# meiva:note
# The reply an `agy` turn streamed before it reported a failure: text the agent already read, and
# evidence about the failure to nobody.
REPLY = "MEIVA_HIDE_FROM_USER\n`wave-watch5` is still running; I will report when #3230 answers."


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
) -> HarnessTurn:
    return HarnessTurn(
        turn_id="turn-1",
        text=text,
        usage=Usage(input_tokens=1, output_tokens=1),
        cost_usd=None,
        subtype=subtype,
        is_error=is_error,
        interrupted=interrupted,
        stop_reason=stop_reason,
        api_error_status=api_error_status,
        errors=errors,
        error_code=error_code,
    )


def test_a_failed_api_call_is_named_by_its_status_and_the_provider_text() -> None:
    message = fault_message(
        "claude_code",
        turn(
            stop_reason="stop_sequence",
            api_error_status=400,
            errors=("API Error: 400 This API key is not scoped to a workspace",),
        ),
    )

    assert message == (
        "claude_code turn turn-1 failed (API 400): "
        "API Error: 400 This API key is not scoped to a workspace"
    )


# meiva:note
# The failure this file exists for after #6498: the turn failed, the CLI said nothing about why,
# and the only text on the turn is the reply the assistant had already written. Saying so beats
# quoting the reply, and the status the CLI does report is kept beside the admission.
def test_the_assistant_reply_is_never_the_failure_detail() -> None:
    message = fault_message("antigravity", turn(text=REPLY, subtype="error", stop_reason="ERROR"))

    assert message == (
        "antigravity turn turn-1 failed (error): harness reported a failure but gave no error"
        " detail (status/stop_reason: ERROR)"
    )
    assert REPLY not in message
    assert "still running" not in message


def test_a_failure_that_reports_nothing_else_still_says_it_has_no_detail() -> None:
    message = fault_message("claude_code", turn(text=REPLY))

    assert message == (
        "claude_code turn turn-1 failed (error): "
        "harness reported a failure but gave no error detail"
    )


# meiva:note
# A stop reason is not a statement about the failure, so it is named as the status it is instead
# of being quoted as the reason -- "usage limit reached" reads the same either way, but
# `stop_sequence` on a dead API call used to read as if it were the cause.
def test_a_stop_reason_is_named_as_the_status_not_as_the_reason() -> None:
    limited = fault_message(
        "claude_code", turn(subtype="failed", stop_reason="usage limit reached")
    )
    status_only = fault_message(
        "claude_code", turn(api_error_status=400, stop_reason="stop_sequence")
    )

    assert limited == (
        "claude_code turn turn-1 failed (failed): harness reported a failure but gave no error"
        " detail (status/stop_reason: usage limit reached)"
    )
    assert status_only == (
        "claude_code turn turn-1 failed (API 400): harness reported a failure but gave no error"
        " detail (status/stop_reason: stop_sequence)"
    )


# meiva:note
# A subtype that says "success" cannot be the failure kind even when the CLI reports no status: the
# turn carries `is_error`, and that is what a reader has to see.
def test_a_success_subtype_is_never_the_failure_kind() -> None:
    message = fault_message("claude_code", turn(text="the connection dropped"))

    assert message == (
        "claude_code turn turn-1 failed (error): "
        "harness reported a failure but gave no error detail"
    )
    assert "the connection dropped" not in message


def test_the_cli_error_list_wins_over_the_result_text() -> None:
    message = fault_message(
        "claude_code", turn(text="the result text", errors=("context window exceeded",))
    )

    assert message == "claude_code turn turn-1 failed (error): context window exceeded"


def test_antigravity_fault_message_prefers_cli_error_over_hidden_text() -> None:
    message = fault_message(
        "antigravity",
        turn(
            text="MEIVA_HIDE_FROM_USER\nhidden assistant text",
            errors=("API error (attempt 1): 500 Internal Server Error",),
        ),
    )

    assert message == (
        "antigravity turn turn-1 failed (error): API error (attempt 1): 500 Internal Server Error"
    )


def test_synthetic_error_code_names_the_kind_and_surfaces_detail() -> None:
    detail = (
        "Failed to authenticate: this login reached its time limit and cannot be renewed. "
        "Run `claude auth login` to sign in again."
    )
    message = fault_message(
        "claude_code",
        turn(
            subtype="success",
            stop_reason="stop_sequence",
            error_code="authentication_failed",
            errors=(detail,),
        ),
    )

    assert message == f"claude_code turn turn-1 failed (authentication_failed): {detail}"
    assert "gave no error detail" not in message


def test_error_code_survives_alongside_http_status_or_empty_errors() -> None:
    with_status = fault_message(
        "claude_code",
        turn(
            api_error_status=404,
            error_code="model_not_found",
            errors=("There's an issue with the selected model.",),
        ),
    )
    without_errors = fault_message(
        "claude_code",
        turn(
            subtype="success",
            stop_reason="stop_sequence",
            error_code="authentication_failed",
        ),
    )

    assert with_status == (
        "claude_code turn turn-1 failed (API 404): model_not_found: "
        "There's an issue with the selected model."
    )
    assert without_errors == (
        "claude_code turn turn-1 failed (authentication_failed): "
        "harness reported a failure but gave no error detail (status/stop_reason: stop_sequence)"
    )


def _recycles(candidate: HarnessTurn) -> bool:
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


def test_sanitize_error_text_redacts_secrets_and_truncates() -> None:
    proxy_val = "fixture-proxypass"
    bearer_val = "fixture-bearer-123"
    header_val = "fixture-api-key"
    json_val = "fixture-json-key"
    env_val = "fixture-env-token"
    sk_val = "sk-" + "fixture-secret-01"
    raw = (
        "  connect failed "
        + "https://"
        + f"proxyuser:{proxy_val}@127.0.0.1:7890 "
        + "Authorization: Bearer "
        + f"{bearer_val} "
        + f'x-api-key: {header_val} {{"api_key": "{json_val}", "token_count": 3}} '
        + f"MEIVA_API_TOKEN={env_val} rejected {sk_val} "
    )
    cleaned = sanitize_error_text(raw)
    assert proxy_val not in cleaned
    assert bearer_val not in cleaned
    assert header_val not in cleaned
    assert json_val not in cleaned
    assert env_val not in cleaned
    assert sk_val not in cleaned
    assert "sk-***" in cleaned
    assert "MEIVA_API_TOKEN=***" in cleaned
    assert "proxyuser:***@127.0.0.1:7890" in cleaned
    assert '"token_count": 3' in cleaned

    long_error = "proxy connect timeout " + ("x" * 1200)
    capped = sanitize_error_text(long_error)
    assert len(capped) == 1000
    assert capped.endswith("...")


def test_quota_classification_recognizes_each_harness_quota_fault() -> None:
    agy_text = (
        "Individual quota reached. Please upgrade your subscription to increase your limits. "
        "Resets in 1h24m27s."
    )
    assert fault_is_quota_exhaustion(outcome=turn(errors=(agy_text,)))
    assert fault_is_quota_exhaustion(outcome=turn(api_error_status=429, error_code="rate_limit"))
    assert fault_is_quota_exhaustion(
        fallback_text="You've hit your usage limit. Try again in 2 hours 30 minutes."
    )
    assert fault_is_quota_exhaustion(
        outcome=turn(errors=("You've hit your limit · resets Nov 23",))
    )


def test_quota_classification_ignores_non_quota_errors() -> None:
    assert not fault_is_quota_exhaustion(
        outcome=turn(api_error_status=401, error_code="authentication_failed")
    )
    assert not fault_is_quota_exhaustion(
        outcome=turn(api_error_status=500, errors=("internal server error",))
    )
    assert not fault_is_quota_exhaustion(fallback_text="connection reset by peer")


BLOCKED = "Please run /login · API Error: 403 Request not allowed"


def test_a_403_the_edge_refused_before_the_api_is_a_blocked_request_not_an_auth_failure() -> None:
    blocked = turn(api_error_status=403, error_code="authentication_failed", errors=(BLOCKED,))

    assert fault_is_request_blocked(blocked)
    assert session_recycle_reason(blocked) is None
    assert not _recycles(blocked)


def test_a_403_with_the_apis_own_reason_stays_a_fatal_permission_failure() -> None:
    forbidden = turn(
        api_error_status=403,
        error_code="authentication_failed",
        errors=("API Error: 403 Your organization does not have access to this model",),
    )

    assert not fault_is_request_blocked(forbidden)
    assert session_recycle_reason(forbidden) == "session authentication failed"


def test_blocked_request_needs_the_403_status_and_a_failed_turn() -> None:
    assert not fault_is_request_blocked(turn(api_error_status=401, errors=(BLOCKED,)))
    assert not fault_is_request_blocked(turn(api_error_status=None, errors=(BLOCKED,)))
    assert not fault_is_request_blocked(turn(api_error_status=403, errors=()))
    assert not fault_is_request_blocked(
        turn(api_error_status=403, errors=(BLOCKED,), is_error=False)
    )
    assert not fault_is_request_blocked(
        turn(api_error_status=403, text=BLOCKED, errors=("unrelated",))
    )
    assert not fault_is_request_blocked(None)
