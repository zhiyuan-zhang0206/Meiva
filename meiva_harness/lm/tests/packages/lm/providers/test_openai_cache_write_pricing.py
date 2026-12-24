from datetime import UTC, datetime
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from base.lm.pricing import CacheTokens, Unpriced, quote
from base.lm.usage.reading import UsageReading
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.usage import UsageOptions, log_usage_from_message
from meiva_harness.lm.usage_reading import reading_kwargs


def test_openai_usage_snapshot_prices_writes_at_the_served_speed(
    model_catalog: ModelCatalog,
    loguru_records: list[dict[str, Any]],
) -> None:
    message = AIMessage(
        content="answer",
        additional_kwargs=reading_kwargs(
            UsageReading(39_205, 205, cache_read=0, cache_write=39_202), service="priority"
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
