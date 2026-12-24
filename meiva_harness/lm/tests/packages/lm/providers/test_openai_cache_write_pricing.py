from datetime import UTC, datetime
from typing import Any

import pytest
from langchain_core.messages import AIMessage

# meiva:note
# The pinned SDK leaves this private helper's dict parameter unparameterized.
from langchain_openai.chat_models.base import (
    _create_usage_metadata_responses,  # pyright: ignore[reportUnknownVariableType]
)

from base.lm.pricing import CacheTokens, Unpriced, quote
from base.lm.usage.reading import UsageReading
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.usage import UsageOptions, log_usage_from_message
from meiva_harness.lm.usage_reading import usage_of


def test_openai_sdk_cache_creation_is_a_default_30_minute_write() -> None:
    usage = _create_usage_metadata_responses(
        {
            "input_tokens": 1_000,
            "output_tokens": 50,
            "input_tokens_details": {"cached_tokens": 200, "cache_write_tokens": 700},
        },
        service_tier="default",
    )
    reading = usage_of(AIMessage(content="", usage_metadata=usage))
    assert isinstance(reading, UsageReading)
    assert reading.cache_tokens("30m") == CacheTokens(read=200, write_30m=700)


def test_openai_usage_snapshot_prices_writes_at_the_served_speed(
    model_catalog: ModelCatalog,
    loguru_records: list[dict[str, Any]],
) -> None:
    message = AIMessage(
        content="answer",
        response_metadata={"service_tier": "priority"},
        usage_metadata=_create_usage_metadata_responses(
            {
                "input_tokens": 39_205,
                "output_tokens": 205,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 39_202},
            },
            service_tier="priority",
        ),
    )
    log_usage_from_message(
        message,
        "gpt-6.1-sol-fast",
        catalog=model_catalog,
        options=UsageOptions(stamp_message=True),
        now=datetime(2026, 10, 8, tzinfo=UTC),
    )
    expected = (3 * 2 + 39_202 * 2.5 + 205 * 10) / 1_000_000 * 2
    snapshot = next(r["extra"] for r in loguru_records if r["extra"].get("event") == "llm_usage")
    assert snapshot["cache_write_30m"] == 39_202
    assert snapshot["cache_write_5m"] == 0
    assert snapshot["price_write_30m"] == 2.5 * 2
    assert snapshot["cost_usd"] == pytest.approx(expected)
    assert "unpriced" not in snapshot
    assert message.additional_kwargs["meiva_usage"]["cost_usd"] == snapshot["cost_usd"]


@pytest.mark.parametrize("writes", [-1, 101])
def test_openai_writes_outside_the_input_are_unpriced(
    model_catalog: ModelCatalog, writes: int
) -> None:
    cache = CacheTokens(write_30m=writes)
    priced = quote("gpt-6.1-sol", 100, 10, cache, prices=model_catalog.prices)
    assert isinstance(priced, Unpriced)
    assert priced.cause == "bad_usage"
