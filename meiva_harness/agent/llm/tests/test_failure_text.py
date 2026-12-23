"""What the user reads when a model call ends their turn."""

from pathlib import Path

import httpx2
import pytest
from openai import AuthenticationError

from meiva_harness.agent.llm.errors import (
    FatalProviderError,
    LLMRetryBudgetExceededError,
)
from meiva_harness.agent.llm.failure_text import model_failure_text
from meiva_harness.lm.providers.registry import build_model_catalog


def _text(home: Path, error: Exception) -> str | None:
    return model_failure_text(error, model="deepseek-flash", catalog=build_model_catalog(home=home))


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (FatalProviderError("k", status=401, error_class="permanent"), "DEEPSEEK_API_KEY"),
        (FatalProviderError("k", status=402, error_class="permanent", billing=True), "credit"),
        (FatalProviderError("k", status=429, error_class="transient", billing=True), "credit"),
        (FatalProviderError("k", status=403, error_class="permanent"), "no permission"),
        (FatalProviderError("k", status=404, error_class="permanent"), "does not offer"),
        (
            FatalProviderError("k", status=400, error_class="permanent", context_overflow=True),
            "Compact the context",
        ),
        # DeepSeek answers 400, not 404, to a model it does not offer.
        (FatalProviderError("k", status=400, error_class="permanent"), "the model deepseek-flash"),
        (FatalProviderError("k", status=422, error_class="permanent"), "would not help"),
        (FatalProviderError("k", status=429, error_class="transient"), "try again later"),
        (LLMRetryBudgetExceededError("k"), "no complete answer"),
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


def test_an_error_that_is_not_the_models_has_no_text(tmp_path: Path) -> None:
    assert _text(tmp_path, RuntimeError("a bug in the harness")) is None


def test_a_refusal_that_no_node_classified_reads_the_same(tmp_path: Path) -> None:
    """The summary call of an automatic compaction raises the provider's own error."""
    response = httpx2.Response(401, request=httpx2.Request("POST", "https://model.invalid"))
    raw = AuthenticationError("key sk-1234 is invalid", response=response, body=None)
    typed = FatalProviderError("k", status=401, error_class="permanent")
    assert _text(tmp_path, raw) == _text(tmp_path, typed)
