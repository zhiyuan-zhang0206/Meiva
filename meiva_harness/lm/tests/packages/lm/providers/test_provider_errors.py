from collections.abc import Mapping

import anthropic
import httpx2
import openai
import pytest
from google.genai.errors import APIError as GoogleAPIError
from google.genai.errors import ClientError, ServerError
from langchain_core.exceptions import ModelError
from langchain_google_genai.chat_models import (
    ChatGoogleGenerativeAIError,
    _handle_client_error,
    _handle_server_error,
)

from meiva_harness.lm.errors import ErrorClass, classify_error


def _sdk_status_error(status: int, body: object = None) -> openai.APIStatusError:
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://audit.invalid"))
    return openai.APIStatusError(f"HTTP {status}", response=response, body=body)


def _genai_error(code: int, details: Mapping[str, object] | None = None) -> GoogleAPIError:
    error_type = ServerError if code >= 500 else ClientError
    return error_type(code, dict(details or {}))


def _google_wrapper(message: str, cause: GoogleAPIError | None) -> Exception:
    if cause is None:
        return ChatGoogleGenerativeAIError(message)
    if not isinstance(cause, (ServerError, ClientError)):
        raise TypeError("test data must construct a concrete SDK error")
    try:
        if isinstance(cause, ServerError):
            _handle_server_error(cause)
        else:
            _handle_client_error(cause, {"model": "gemini-3.7-flash"})
    except Exception as error:
        return error
    raise AssertionError("official handler must raise")


@pytest.mark.parametrize("status", [400, 401, 413])
def test_permanent_statuses(status: int) -> None:
    result = classify_error(_sdk_status_error(status))
    assert result.error_class is ErrorClass.PERMANENT
    assert result.status == status


@pytest.mark.parametrize("status", [429, 529])
def test_transient_statuses(status: int) -> None:
    result = classify_error(_sdk_status_error(status))
    assert result.error_class is ErrorClass.TRANSIENT
    assert result.status == status


def test_unrecognized_status_is_unknown_not_guessed() -> None:
    result = classify_error(_sdk_status_error(418))
    assert result.error_class is ErrorClass.UNKNOWN
    assert result.status == 418


def test_transport_errors_are_transient() -> None:
    req = httpx2.Request("POST", "http://x")
    transport_excs: list[BaseException] = [
        anthropic.APIConnectionError(request=req),
        openai.APITimeoutError(request=req),
    ]
    for exc in transport_excs:
        result = classify_error(exc)
        assert result.error_class is ErrorClass.TRANSIENT, exc
        assert result.status is None


def test_error_type_extracted_from_body() -> None:
    result = classify_error(
        _sdk_status_error(429, {"error": {"type": "engine_overloaded_error", "message": "busy"}})
    )
    assert result.error_type == "engine_overloaded_error"
    assert result.error_class is ErrorClass.TRANSIENT


def test_error_type_none_on_malformed_body() -> None:
    result = classify_error(_sdk_status_error(500, "not-a-dict"))
    assert result.error_type is None
    assert result.error_class is ErrorClass.TRANSIENT


def test_402_is_billing() -> None:
    result = classify_error(_sdk_status_error(402))
    assert result.billing is True
    assert result.error_class is ErrorClass.PERMANENT


@pytest.mark.parametrize(
    "error_type",
    [
        "insufficient_quota",
        "insufficient_balance",
        "exceeded_current_quota_error",
    ],
)
def test_billing_error_types_are_billing(error_type: str) -> None:
    exc = _sdk_status_error(429, {"error": {"type": error_type, "message": "no balance"}})
    assert classify_error(exc).billing is True


@pytest.mark.parametrize(
    "error_code",
    [
        "Arrearage",
        "PrepaidBillOverdue",
    ],
)
def test_dashscope_billing_codes_are_billing(error_code: str) -> None:
    # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
    exc = _sdk_status_error(
        400,
        {"error": {"type": "invalid_request_error", "code": error_code, "message": "no balance"}},
    )
    assert classify_error(exc).billing is True


def test_billing_code_match_does_not_widen_the_reported_error_type() -> None:
    # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
    exc = _sdk_status_error(
        400, {"error": {"type": "invalid_request_error", "code": "Arrearage", "message": "x"}}
    )
    result = classify_error(exc)
    assert result.billing is True
    assert result.error_type == "invalid_request_error"


def test_context_overflow_400_with_length_message() -> None:
    exc = _sdk_status_error(
        400,
        {
            "error": {
                "type": "invalid_request_error",
                "message": (
                    "This model's maximum context length is 1048576 tokens. "
                    "However, you requested 1076056 tokens (692056 in the "
                    "messages, 384000 in the completion). Please reduce the "
                    "length of the messages or completion."
                ),
            }
        },
    )
    result = classify_error(exc)
    assert result.error_class is ErrorClass.PERMANENT
    assert result.context_overflow is True


def test_context_overflow_error_type_vocabulary() -> None:
    exc = _sdk_status_error(400, {"error": {"type": "context_length_exceeded"}})
    assert classify_error(exc).context_overflow is True


def test_request_too_large_413_is_context_overflow() -> None:
    exc = _sdk_status_error(
        413,
        {
            "type": "error",
            "error": {
                "type": "request_too_large",
                "message": "Request exceeds the maximum allowed number of bytes.",
            },
        },
    )
    result = classify_error(exc)
    assert result.error_class is ErrorClass.PERMANENT
    assert result.context_overflow is True
    assert result.billing is False


def test_anthropic_credit_balance_400_is_billing() -> None:
    message = (
        "Your credit balance is too low to access the Anthropic API. "
        "Please go to Plans & Billing to upgrade or purchase credits."
    )
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    result = classify_error(_sdk_status_error(400, body))
    assert result.error_class is ErrorClass.PERMANENT
    assert result.billing is True
    assert result.context_overflow is False
    # The phrase counts only under the status its vendor sends it with.
    assert classify_error(_sdk_status_error(429, body)).billing is False


def test_schema_400_is_not_context_overflow() -> None:
    exc = _sdk_status_error(
        400, {"error": {"type": "invalid_request_error", "message": "bad schema"}}
    )
    result = classify_error(exc)
    assert result.error_class is ErrorClass.PERMANENT
    assert result.context_overflow is False


_GEMINI_PREPAY_DETAILS: Mapping[str, object] = {
    "error": {
        "code": 429,
        "message": (
            "Your prepayment credits are depleted. Please go to AI Studio at "
            "https://ai.studio/projects to manage your project and billing. Learn more "
            "at https://ai.google.dev/gemini-api/docs/billing#prepay. "
        ),
        "status": "RESOURCE_EXHAUSTED",
    }
}


def test_google_genai_prepay_depletion_is_billing() -> None:
    # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
    exc = _genai_error(429, _GEMINI_PREPAY_DETAILS)
    result = classify_error(exc)
    assert result.status == 429
    assert result.error_class is ErrorClass.TRANSIENT
    assert result.billing is True
    assert result.error_type is None
    assert result.error_code is None


def test_langchain_wrapper_reveals_chained_genai_billing() -> None:
    cause = _genai_error(429, _GEMINI_PREPAY_DETAILS)
    wrapper = _google_wrapper(
        f"Error calling model 'gemini-3.7-flash' (RESOURCE_EXHAUSTED): {cause}", cause
    )
    result = classify_error(wrapper)
    assert result.billing is True
    assert result.status == 429
    assert result.error_class is ErrorClass.TRANSIENT
    assert result.provider == type(wrapper).__module__.split(".", 1)[0]


def test_generic_google_wrapper_cannot_borrow_transient_sdk_cause() -> None:
    cause = _genai_error(408, {"error": {"message": "request failed"}})
    wrapper = _google_wrapper(str(cause), cause)
    assert not isinstance(wrapper, ModelError)
    assert classify_error(cause).error_class is ErrorClass.TRANSIENT
    classified = classify_error(wrapper)
    assert classified.error_class is ErrorClass.UNKNOWN
    assert classified.status is None


def test_google_genai_rate_limit_429_is_not_billing() -> None:
    # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
    details = {
        "error": {
            "code": 429,
            "message": "429 RESOURCE_EXHAUSTED. Quota exceeded for metric requests per minute.",
            "status": "RESOURCE_EXHAUSTED",
        }
    }
    result = classify_error(_genai_error(429, details))
    assert result.error_class is ErrorClass.TRANSIENT
    assert result.billing is False


def test_google_genai_400_wrapper_classifies_permanent() -> None:
    cause = _genai_error(
        400, {"error": {"message": "invalid argument", "status": "INVALID_ARGUMENT"}}
    )
    wrapper = _google_wrapper(
        f"Error calling model 'gemini-3.7-flash' (INVALID_ARGUMENT): {cause}", cause
    )
    result = classify_error(wrapper)
    assert result.status == 400
    assert result.error_class is ErrorClass.PERMANENT
    assert result.billing is False


def test_google_genai_5xx_classifies_transient() -> None:
    exc = _genai_error(503, {"error": {"message": "unavailable", "status": "UNAVAILABLE"}})
    result = classify_error(exc)
    assert result.status == 503
    assert result.error_class is ErrorClass.TRANSIENT
    assert result.billing is False


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, None),
        (429, {"error": {"type": "rate_limit_error", "message": "slow down"}}),
        (429, {"error": {"type": "invalid_request_error", "code": "Throttling.AllocationQuota"}}),
    ],
)
def test_non_billing_failures_are_not_billing(status: int, body: object) -> None:
    assert classify_error(_sdk_status_error(status, body)).billing is False
