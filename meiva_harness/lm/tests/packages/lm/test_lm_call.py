"""`meiva_harness/lm/call.py` unit tests — the shared model-call tail.

`extract_text` / `invoke_text` / `answer_text` are the one copy of the
"invoke -> flatten -> empty-check, wrapped in the caller's error type" tail
that `meiva.web.fetch`'s answer step and `meiva.understand`'s text/media paths
used to each inline.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import httpx2
import openai
import pytest
from langchain_core.messages import AIMessage
from pydantic import BaseModel, ValidationError

from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort
from base.host.env.agent_slices import ModelOverrides
from base.host.env.tests.configuration import model_overrides
from base.lm.provider_keys import ProviderKeys
from base.log.tests.log_records import LogRecords
from meiva_harness.lm.call import answer_text, extract_text, invoke_text
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.errors import build_refusal_reason
from meiva_harness.lm.tests.packages.model_catalog import inert_keys


# meiva:note
# The seeded generator these cases hand `meiva_harness.lm.call`: seeded, so a case that asserts a wait reads
# the same draw every run. It is local because `base/packages` may not reach `base.clock`, whose
# `tests/seeded_rng.py` is the shared helper for the limbs that declare the clock.
def _seeded_rng(seed: int = 0) -> random.Random:
    return random.Random(seed)  # noqa: S311


# meiva:note
# The retry waits land in `sleeps` instead of sleeping. Local, because this package may not reach
# the clock's manual timers, and the seam needs nothing more than a recorder.
class _RecordingSleep:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


class _FakeResponse:
    def __init__(self, content: Any) -> None:
        self.content = content
        self.response_metadata = {"usage": 1}


class _FakeLLM:
    def __init__(self, response: Any, *, model_name: str | None = None) -> None:
        self._response = response
        self.model_name = model_name
        self.messages: list[Any] = []

    def invoke(self, messages: list[Any]) -> Any:
        self.messages = messages
        return self._response


def _now() -> datetime:
    return datetime(2026, 8, 17, tzinfo=UTC)


# ─── extract_text ─────────────────────────────────────────────────────────


def test_extract_text_str_passthrough() -> None:
    assert extract_text(_FakeResponse("hello")) == "hello"


def test_extract_text_joins_text_blocks_skipping_non_text() -> None:
    resp = _FakeResponse(
        [
            {"type": "text", "text": "a"},
            {"type": "text", "text": "b"},
            {"type": "image", "text": "skip me"},
            {"type": "text", "text": ""},
        ]
    )
    assert extract_text(resp) == "a\nb"


def test_extract_text_stringifies_other_shapes() -> None:
    assert extract_text(_FakeResponse(123)) == "123"


# ─── invoke_text ──────────────────────────────────────────────────────────


def test_invoke_text_returns_flattened_text(*, model_catalog: ModelCatalog) -> None:
    llm = _FakeLLM(_FakeResponse("answer"))
    out = invoke_text(
        llm,
        [{"type": "text", "text": "q"}],
        desc="d",
        error_type=ValueError,
        catalog=model_catalog,
        now=_now,
        rng=_seeded_rng(),
    )
    assert out == "answer"
    assert llm.messages[0].content == [{"type": "text", "text": "q"}]


def test_invoke_text_logs_priced_chat_usage_with_source(
    loguru_records: list[dict[str, Any]], *, model_catalog: ModelCatalog
) -> None:
    """A successful auxiliary text call enters the durable usage ledger.

    Removing the usage emitter would leave ``meiva.web.fetch`` and
    ``meiva.understand`` invisible to per-agent cost accounting even though
    their billing spans still exist.
    """
    llm = _FakeLLM(
        AIMessage(
            content="answer",
            usage_metadata={
                "input_tokens": 100,
                "output_tokens": 10,
                "total_tokens": 110,
                "input_token_details": {"cache_read": 20},
                "output_token_details": {"reasoning": 4},
            },
        ),
        model_name="deepseek-v4-pro",
    )

    assert (
        invoke_text(
            llm,
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            usage_source="web.fetch",
            catalog=model_catalog,
            now=_now,
            rng=_seeded_rng(),
        )
        == "answer"
    )

    [record] = [record for record in loguru_records if record["extra"].get("event") == "llm_usage"]
    extra = record["extra"]
    assert extra["calls"] == 1
    assert extra["in_total"] == 100
    assert extra["cache_read"] == 20
    assert extra["out_total"] == 10
    assert extra["reasoning"] == 4
    assert extra["model"] == "deepseek-v4-pro"
    assert extra["usage_kind"] == "chat"
    assert extra["source"] == "web.fetch"
    assert extra["transport_source"] == "system"
    assert extra["cost_usd"] > 0


def test_invoke_text_skips_usage_log_without_usage_metadata(
    loguru_records: list[dict[str, Any]], *, model_catalog: ModelCatalog
) -> None:
    """A response without provider token counts must not masquerade as metered."""
    llm = _FakeLLM(_FakeResponse("answer"), model_name="deepseek-v4-pro")

    assert (
        invoke_text(
            llm,
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            catalog=model_catalog,
            now=_now,
            rng=_seeded_rng(),
        )
        == "answer"
    )

    assert not [record for record in loguru_records if record["extra"].get("event") == "llm_usage"]


def test_invoke_text_empty_response_raises_error_type(*, model_catalog: ModelCatalog) -> None:
    """An empty (safety-blocked) response raises the caller's error type, not
    a silent empty string."""
    llm = _FakeLLM(_FakeResponse(""))
    with pytest.raises(ValueError, match="empty response"):
        invoke_text(
            llm,
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            catalog=model_catalog,
            now=_now,
            rng=_seeded_rng(),
        )


def test_invoke_text_upstream_error_wrapped_in_error_type(
    loguru_records: LogRecords, *, model_catalog: ModelCatalog
) -> None:
    class _Boom:
        def invoke(self, messages: list[Any]) -> Any:
            response = httpx2.Response(429, request=httpx2.Request("POST", "https://audit.invalid"))
            raise openai.RateLimitError("rate limit exceeded", response=response, body=None)

    with pytest.raises(KeyError, match="rate limit"):
        invoke_text(
            _Boom(),
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=KeyError,
            model="deepseek-v4-pro",
            catalog=model_catalog,
            now=_now,
            rng=_seeded_rng(),
        )
    events = loguru_records.events("llm_provider_error")
    assert events[-1]["extra"]["status"] == 429
    assert events[-1]["extra"]["vendor"] == "deepseek"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (
            {"message": "this model does not support images", "input": "SECRET MATERIAL"},
            "HTTP 400: this model does not support images",
        ),
        (
            {"detail": [{"msg": "bad", "input": "SECRET MATERIAL"}]},
            "HTTP 400: the provider gave no message",
        ),
    ],
)
def test_a_refusal_gives_the_providers_message_without_its_body(
    body: dict[str, Any], reason: str, *, model_catalog: ModelCatalog
) -> None:
    class _Refusing:
        def invoke(self, messages: list[Any]) -> Any:
            response = httpx2.Response(400, request=httpx2.Request("POST", "https://audit.invalid"))
            raise openai.BadRequestError(f"Error code: 400 - {body}", response=response, body=body)

    with pytest.raises(KeyError) as raised:
        invoke_text(
            _Refusing(),
            [{"type": "text", "text": "SECRET MATERIAL"}],
            desc="d",
            error_type=KeyError,
            catalog=model_catalog,
            now=_now,
            rng=_seeded_rng(),
        )

    assert reason in str(raised.value)
    assert "SECRET MATERIAL" not in str(raised.value)


class _Options(BaseModel):
    api_key: int


def test_a_refused_build_option_is_named_without_its_value() -> None:
    with pytest.raises(ValidationError) as refused:
        _Options.model_validate({"api_key": "sk-secret"})

    reason = build_refusal_reason(refused.value)

    assert reason.startswith("api_key: ")
    assert "sk-secret" not in reason


# ─── answer_text ──────────────────────────────────────────────────────────


def test_answer_text_happy_path(
    monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
) -> None:
    """Builds the model at the given effort and answers prompt vs material."""
    captured: dict[str, Any] = {}

    def _fake_build(
        model: str,
        *,
        catalog: ModelCatalog,
        keys: ProviderKeys,
        llm_override: str,
        overrides: ModelOverrides,
        reasoning_effort: Any = None,
        timeout: float | None = None,
    ) -> Any:
        assert catalog is model_catalog
        captured["model"] = model
        captured["effort"] = reasoning_effort
        return _FakeLLM(_FakeResponse("answer"))

    out = answer_text(
        "the prompt",
        "the material",
        model="m1",
        effort=ReasoningEffort.HIGH,
        error_type=ValueError,
        desc="d",
        catalog=model_catalog,
        keys=inert_keys(model_catalog),
        llm_override="",
        overrides=model_overrides(),
        build_chat_model=_fake_build,
        now=_now,
        rng=_seeded_rng(),
    )
    assert out == "answer"
    assert captured == {"model": "m1", "effort": ReasoningEffort.HIGH}


def test_answer_text_build_failure_raises_error_type(
    monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
) -> None:
    """A build failure (missing API key etc.) surfaces as the caller's error
    type with the reason — the fetch-path contract."""

    def _fail(
        model: str,
        *,
        catalog: ModelCatalog,
        keys: ProviderKeys,
        llm_override: str,
        overrides: ModelOverrides,
        reasoning_effort: Any = None,
        timeout: float | None = None,
    ) -> Any:
        raise RuntimeError("DEEPSEEK_API_KEY not set")

    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        answer_text(
            "p",
            "m",
            model="m1",
            effort="low",
            error_type=ValueError,
            desc="d",
            catalog=model_catalog,
            keys=inert_keys(model_catalog),
            llm_override="",
            overrides=model_overrides(),
            build_chat_model=_fail,
            now=_now,
            rng=_seeded_rng(),
        )


def test_answer_text_build_failure_uses_build_error_when_given(
    monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
) -> None:
    """The fetch path passes `build_error` to keep its "for <url>" wording."""
    seen: dict[str, Any] = {}

    def _fail(
        model: str,
        *,
        catalog: ModelCatalog,
        keys: ProviderKeys,
        llm_override: str,
        overrides: ModelOverrides,
        reasoning_effort: Any = None,
        timeout: float | None = None,
    ) -> Any:
        raise RuntimeError("DEEPSEEK_API_KEY not set")

    def _wrap(model: str, reason: str) -> Exception:
        seen["model"] = model
        return KeyError(f"Building model {model!r} for <url> failed: {reason}")

    with pytest.raises(KeyError, match=r"Building model 'm1' for <url> failed"):
        answer_text(
            "p",
            "m",
            model="m1",
            effort="low",
            error_type=ValueError,
            desc="d",
            build_error=_wrap,
            catalog=model_catalog,
            keys=inert_keys(model_catalog),
            llm_override="",
            overrides=model_overrides(),
            build_chat_model=_fail,
            now=_now,
            rng=_seeded_rng(),
        )
    assert seen["model"] == "m1"


# ─── invoke_text retry ────────────────────────────────────────────────────


def test_invoke_text_retries_transient_then_succeeds(*, model_catalog: ModelCatalog) -> None:
    """A TRANSIENT provider failure (transport class) is retried when
    `retry_attempts` allows, and a later success returns normally."""
    timers = _RecordingSleep()

    calls = {"n": 0}

    class _Flaky:
        def invoke(self, messages: list[Any]) -> Any:
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ConnectError("boom")
            return _FakeResponse("answer")

    out = invoke_text(
        _Flaky(),
        [{"type": "text", "text": "q"}],
        desc="d",
        error_type=ValueError,
        retry_attempts=2,
        retry_delay_seconds=0.0,
        retry_jitter="none",
        catalog=model_catalog,
        sleep=timers.sleep,
        now=_now,
        rng=_seeded_rng(),
    )
    assert out == "answer"
    assert calls["n"] == 2
    assert timers.sleeps == [0.0]


def test_invoke_text_retry_exhausted_raises_error_type(*, model_catalog: ModelCatalog) -> None:
    """A failure that persists past the retry budget raises the caller's
    error type with the attempt count in the message."""
    timers = _RecordingSleep()

    class _Always:
        def invoke(self, messages: list[Any]) -> Any:
            raise httpx.ConnectError("boom")

    with pytest.raises(ValueError, match="after 2 attempt"):
        invoke_text(
            _Always(),
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            retry_attempts=1,
            retry_delay_seconds=0.0,
            retry_jitter="none",
            catalog=model_catalog,
            sleep=timers.sleep,
            now=_now,
            rng=_seeded_rng(),
        )
    assert timers.sleeps == [0.0]


def test_invoke_text_retry_uses_exponential_backoff(*, model_catalog: ModelCatalog) -> None:
    """Retry waits double per attempt (base 2 → 4 → 8…) capped at
    retry_max_delay_seconds, plus jitter; the base itself is not re-added."""
    timers = _RecordingSleep()

    class _Always:
        def invoke(self, messages: list[Any]) -> Any:
            raise httpx.ConnectError("boom")

    with pytest.raises(ValueError, match="after 4 attempt"):
        invoke_text(
            _Always(),
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            retry_attempts=3,
            retry_delay_seconds=2.0,
            retry_max_delay_seconds=30.0,
            retry_jitter="none",
            catalog=model_catalog,
            sleep=timers.sleep,
            now=_now,
            rng=_seeded_rng(),
        )
    assert timers.sleeps == [2.0, 4.0, 8.0]


def test_invoke_text_retry_backoff_capped(*, model_catalog: ModelCatalog) -> None:
    """The exponential sequence stops growing at retry_max_delay_seconds."""
    timers = _RecordingSleep()

    class _Always:
        def invoke(self, messages: list[Any]) -> Any:
            raise httpx.ConnectError("boom")

    with pytest.raises(ValueError, match="after 5 attempt"):
        invoke_text(
            _Always(),
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            retry_attempts=4,
            retry_delay_seconds=2.0,
            retry_max_delay_seconds=5.0,
            retry_jitter="none",
            catalog=model_catalog,
            sleep=timers.sleep,
            now=_now,
            rng=_seeded_rng(),
        )
    assert timers.sleeps == [2.0, 4.0, 5.0, 5.0]


class _RetryAfterLLM:
    """An llm whose invoke always raises a 429-shaped TRANSIENT error carrying
    a Retry-After response header — the provider-SDK error shape."""

    def __init__(self, header: tuple[str, str]) -> None:
        self._header = header

    def invoke(self, messages: list[Any]) -> Any:
        response = httpx2.Response(
            429,
            request=httpx2.Request("POST", "https://audit.invalid"),
            headers={self._header[0]: self._header[1]},
        )
        raise openai.RateLimitError("429 rate limited", response=response, body=None)


def test_invoke_text_retry_respects_retry_after(*, model_catalog: ModelCatalog) -> None:
    """A provider Retry-After header longer than the backoff wins (capped at
    120s), plus jitter — mirroring the SDKs' own header reading at our layer."""
    timers = _RecordingSleep()

    with pytest.raises(ValueError, match="429"):
        invoke_text(
            _RetryAfterLLM(("Retry-After", "45")),
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            retry_attempts=2,
            retry_delay_seconds=2.0,
            retry_jitter="none",
            catalog=model_catalog,
            sleep=timers.sleep,
            now=_now,
            rng=_seeded_rng(),
        )
    # attempt 1 backoff would be 2s, but Retry-After 45 wins; attempt 2 too.
    assert timers.sleeps == [45.0, 45.0]


def test_invoke_text_retry_after_capped_at_120(*, model_catalog: ModelCatalog) -> None:
    """A Retry-After above 120s is ignored (treated as absent) — the backoff
    sequence applies instead."""
    timers = _RecordingSleep()

    with pytest.raises(ValueError, match="429"):
        invoke_text(
            _RetryAfterLLM(("Retry-After", "300")),
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            retry_attempts=2,
            retry_delay_seconds=2.0,
            retry_jitter="none",
            catalog=model_catalog,
            sleep=timers.sleep,
            now=_now,
            rng=_seeded_rng(),
        )
    assert timers.sleeps == [2.0, 4.0]  # Retry-After 300 ignored


def test_invoke_text_retry_after_ms_header(*, model_catalog: ModelCatalog) -> None:
    """`retry-after-ms` (the SDKs' non-standard precision header) is honored."""
    timers = _RecordingSleep()

    with pytest.raises(ValueError, match="429"):
        invoke_text(
            _RetryAfterLLM(("retry-after-ms", "7000")),
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            retry_attempts=1,
            retry_delay_seconds=2.0,
            retry_jitter="none",
            catalog=model_catalog,
            sleep=timers.sleep,
            now=_now,
            rng=_seeded_rng(),
        )
    assert timers.sleeps == [7.0]  # 7000ms → 7s, longer than the 2s backoff


def test_invoke_text_does_not_retry_permanent(*, model_catalog: ModelCatalog) -> None:
    """A PERMANENT provider rejection (e.g. 401) is deterministic — never
    retried even with a retry budget."""
    calls = {"n": 0}

    class _Auth:
        def invoke(self, messages: list[Any]) -> Any:
            calls["n"] += 1
            response = httpx2.Response(401, request=httpx2.Request("POST", "https://audit.invalid"))
            raise openai.AuthenticationError("401 unauthorized", response=response, body=None)

    with pytest.raises(ValueError, match="401"):
        invoke_text(
            _Auth(),
            [{"type": "text", "text": "q"}],
            desc="d",
            error_type=ValueError,
            retry_attempts=3,
            retry_delay_seconds=0.0,
            catalog=model_catalog,
            now=_now,
            rng=_seeded_rng(),
        )
    assert calls["n"] == 1  # no retry on PERMANENT


def test_invoke_response_attributes_usage_to_the_given_agent(
    loguru_records: list[dict[str, Any]], *, model_catalog: ModelCatalog
) -> None:
    """A daemon call made for an agent passes its id; the usage row carries it."""
    from meiva_harness.lm.call import invoke_response

    usage: Any = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    llm = _FakeLLM(AIMessage(content="x", usage_metadata=usage), model_name="deepseek-v4-pro")

    invoke_response(
        llm,
        [],
        desc="d",
        error_type=ValueError,
        usage_source="hierarchy.group",
        usage_agent_id=UUID(int=42),
        catalog=model_catalog,
        now=_now,
        rng=_seeded_rng(),
    )

    [record] = [r for r in loguru_records if r["extra"].get("event") == "llm_usage"]
    assert record["extra"]["agent_id"] == UUID(int=42)
    assert record["extra"]["source"] == "hierarchy.group"
    assert record["extra"]["usage_kind"] == "chat"
