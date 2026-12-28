"""What the user reads when a model call ends their turn."""

from pathlib import Path

import httpx2
import pytest
from google.genai.errors import ClientError
from openai import AuthenticationError, RateLimitError

from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from meiva_harness.agent.llm.errors import (
    FatalProviderError,
    classify_and_log_provider_error,
)
from meiva_harness.agent.llm.failure_text import model_failure_text
from meiva_harness.lm.providers.registry import build_model_catalog


def _text(home: Path, error: Exception, model: str = "deepseek-flash") -> str | None:
    return model_failure_text(error, model=model, catalog=build_model_catalog(home=home))


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (
            FatalProviderError("k", status=401, error_class="permanent"),
            "DEEPSEEK_API_KEY",
        ),
        (FatalProviderError("k", status=402, error_class="permanent", billing=True), "credit"),
    ],
)
def test_a_model_failure_names_the_provider_and_what_to_do(
    tmp_path: Path, error: Exception, said: str
) -> None:
    text = _text(tmp_path, error)
    assert text is not None and text.startswith("DeepSeek ") and said in text


def test_the_text_never_quotes_the_provider(tmp_path: Path) -> None:
    text = _text(tmp_path, FatalProviderError("key sk-1234 is invalid", status=401))
    assert text is not None and "sk-1234" not in text
    assert "DEEPSEEK_API_KEY" in text


def test_an_error_that_is_not_the_models_has_no_text(tmp_path: Path) -> None:
    assert _text(tmp_path, RuntimeError("a bug in the harness")) is None


def test_a_refusal_that_no_node_classified_reads_the_same(tmp_path: Path) -> None:
    """The summary call of an automatic compaction raises the provider's own error."""
    response = httpx2.Response(401, request=httpx2.Request("POST", "https://model.invalid"))
    raw = AuthenticationError("key sk-1234 is invalid", response=response, body=None)
    typed = FatalProviderError("k", status=401, error_class="permanent")
    assert _text(tmp_path, raw) == _text(tmp_path, typed)


def _rate_limited(body: dict[str, str]) -> RateLimitError:
    response = httpx2.Response(429, request=httpx2.Request("POST", "https://model.invalid"))
    return RateLimitError("no", response=response, body=body)


def _google_refusal(status: int, code: str, message: str) -> ClientError:
    return ClientError(status, {"error": {"code": status, "status": code, "message": message}})


@pytest.mark.parametrize(
    ("model", "error"),
    [
        ("gpt-6-sol", _rate_limited({"type": "insufficient_quota"})),
        ("kimi-k3", _rate_limited({"type": "exceeded_current_quota_error"})),
        ("qwen3.8-max", _rate_limited({"code": "PostpaidBillOverdue"})),
        (
            "gemini-4-neon",
            _google_refusal(429, "RESOURCE_EXHAUSTED", "Your prepayment credits are depleted."),
        ),
    ],
)
def test_an_account_without_credit_is_named_after_the_retries_too(
    tmp_path: Path, model: str, error: Exception
) -> None:
    """These arrive as a 429, which is retried; the last one leaves the node as it is."""
    text = _text(tmp_path, error, model)
    assert text is not None and "out of credit or quota" in text


def test_a_plain_rate_limit_is_worth_another_message(tmp_path: Path) -> None:
    text = _text(tmp_path, _rate_limited({"code": "rate_limit_exceeded"}), "gpt-6-sol")
    assert text is not None and "Send a message to try again" in text


@pytest.mark.parametrize(
    "message",
    [
        "API key not valid. Please pass a valid API key.",
        "API key expired. Please renew the API key.",
    ],
)
def test_a_google_key_refused_with_400_is_named(tmp_path: Path, message: str) -> None:
    raw = _google_refusal(400, "INVALID_ARGUMENT", message)
    fatal = classify_and_log_provider_error(
        raw,
        AgentSlices.resolve({"llm_model": "gemini-4-neon"}, default_reader=defaults()),
        catalog=build_model_catalog(home=tmp_path),
    )
    assert fatal is not None
    for error in (raw, fatal):
        text = _text(tmp_path, error, "gemini-4-neon")
        assert text is not None and "GEMINI_API_KEY" in text


def test_another_google_400_does_not_blame_the_key(tmp_path: Path) -> None:
    raw = _google_refusal(400, "INVALID_ARGUMENT", "Request contains an invalid argument.")
    text = _text(tmp_path, raw, "gemini-4-neon")
    assert text is not None and "GEMINI_API_KEY" not in text
