"""Fast IDs preserve selection, vendor requests and actual-service accounting."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import cast

import pytest
from langchain_core.messages import AIMessage, HumanMessage, UsageMetadata
from langchain_openai import ChatOpenAI

from base.host.env.tests.configuration import model_overrides
from base.lm.pricing import Unpriced
from base.lm.provider_keys import ProviderKeys
from base.log.tests.log_records import LogRecords
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.compat.anthropic_thinking import ThinkingTokensChatAnthropic
from meiva_harness.lm.factory import build_chat_model
from meiva_harness.lm.reasoning import extract_reasoning_tokens
from meiva_harness.lm.usage import log_usage_from_message, usage_model
from meiva_harness.lm.usage.tokens import reported_usage


def _section(payload: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = payload[key]
    assert isinstance(value, Mapping)
    return cast("Mapping[str, object]", value)


@pytest.mark.parametrize("fast", [False, True])
def test_openai_wire_model_and_service_tier(
    monkeypatch: pytest.MonkeyPatch, fast: bool, *, model_catalog: ModelCatalog
) -> None:
    model = build_chat_model(
        "gpt-6.1-sol-fast" if fast else "gpt-6.1-sol",
        catalog=model_catalog,
        keys=ProviderKeys({"OPENAI_API_KEY": "test-key"}),
        llm_override="",
        overrides=model_overrides(),
    )
    assert isinstance(model, ChatOpenAI)
    # The pinned SDK leaves this private payload method's dict unparameterized.
    payload = cast(
        "dict[str, object]",
        model._get_request_payload([HumanMessage(content="Hello")]),  # pyright: ignore[reportUnknownMemberType]
    )
    assert payload["model"] == "gpt-6.1-sol"
    assert payload["service_tier"] == ("fast" if fast else "default")
    assert _section(payload, "reasoning")["effort"] == "medium"


@pytest.mark.parametrize("fast", [False, True])
def test_anthropic_wire_model_speed_and_beta(
    monkeypatch: pytest.MonkeyPatch,
    fast: bool,
    *,
    model_catalog: ModelCatalog,
) -> None:
    model = build_chat_model(
        "claude-opus-5-5-fast" if fast else "claude-opus-5-5",
        catalog=model_catalog,
        keys=ProviderKeys({"ANTHROPIC_API_KEY": "test-key"}),
        llm_override="",
        overrides=model_overrides(),
    )
    assert isinstance(model, ThinkingTokensChatAnthropic)
    # Exercise the SDK's actual wire conversion despite its incomplete typing.
    payload = model._get_request_payload([HumanMessage(content="Hello")])  # pyright: ignore[reportUnknownMemberType]
    assert payload["model"] == "claude-opus-5-5"
    assert _section(payload, "output_config")["effort"] == "medium"
    if fast:
        assert payload["speed"] == "fast"
        assert "fast-mode-2026-02-01" in cast("list[str]", payload["betas"])
    else:
        assert "speed" not in payload


@pytest.mark.parametrize(
    ("tier", "expected"),
    [("priority", "gpt-6.1-sol-fast"), ("default", "gpt-6.1-sol")],
)
def test_openai_actual_service_controls_usage_and_price(
    tier: str, expected: str, loguru_records: LogRecords, *, model_catalog: ModelCatalog
) -> None:
    message = AIMessage(
        content="answer",
        response_metadata={"service_tier": tier, "model_name": "gpt-6.1-sol"},
        usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )
    assert usage_model(message, "gpt-6.1-sol-fast", catalog=model_catalog) == expected
    log_usage_from_message(
        message,
        "gpt-6.1-sol-fast",
        catalog=model_catalog,
        now=datetime(2026, 10, 7, 12, tzinfo=UTC),
    )
    [row] = loguru_records.extras(event="llm_usage")
    assert row["cost_usd"] == pytest.approx(0.0003 if tier == "default" else 0.0006)


def test_a_fast_call_without_a_receipt_is_unpriced(*, model_catalog: ModelCatalog) -> None:
    served = usage_model(
        AIMessage(content="answer", response_metadata={}),
        "gpt-6.1-sol-fast",
        catalog=model_catalog,
    )
    assert isinstance(served, Unpriced)
    assert served.cause == "unknown_service"


def test_priority_token_details_keep_cache_discount_and_reasoning() -> None:
    message = AIMessage(
        content="answer",
        usage_metadata=cast(
            UsageMetadata,
            {
                "input_tokens": 100,
                "output_tokens": 40,
                "total_tokens": 140,
                "input_token_details": {"priority_cache_read": 80},
                "output_token_details": {"priority_reasoning": 30},
            },
        ),
    )
    usage = reported_usage(message, default_ttl="30m")
    assert (usage.tokens_in, usage.tokens_out, usage.cache_read) == (100, 40, 80)
    assert extract_reasoning_tokens(message.usage_metadata) == 30
