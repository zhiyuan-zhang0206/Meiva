from datetime import UTC, datetime
from typing import Any

import pytest
from anthropic.types import Usage
from langchain_anthropic.chat_models import _create_usage_metadata
from langchain_core.messages import AIMessage

from base.lm import pricing
from base.lm.pricing import CacheTokens, CostQuote, Unpriced, quote
from base.lm.pricing.cache_writes import cache_write_tokens
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.usage import UsageOptions, log_usage_from_message


@pytest.fixture
def prices(model_catalog: ModelCatalog) -> pricing.PriceBook:
    return model_catalog.prices


def test_mixed_ttl_usage_from_pinned_sdk_prices_each_input_token_once(
    prices: pricing.PriceBook,
) -> None:
    usage = Usage.model_validate(
        {
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_input_tokens": 200,
            "cache_creation_input_tokens": 700,
            "cache_creation": {"ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 400},
        }
    )
    metadata = _create_usage_metadata(usage)
    assert metadata["input_tokens"] == 1_000
    writes = cache_write_tokens(metadata.get("input_token_details") or {})
    assert not isinstance(writes, Unpriced)
    assert writes == (300, 400, 0)
    priced = quote(
        "claude-opus-5-5",
        1_000,
        50,
        CacheTokens(read=200, write_5m=writes[0], write_1h=writes[1]),
        prices=prices,
    )
    assert isinstance(priced, CostQuote)
    assert priced.cost_usd == pytest.approx(
        (100 * 4 + 200 * 0.2 + 300 * 5 + 400 * 8 + 50 * 20) / 1_000_000
    )


@pytest.mark.parametrize(
    "details,expected",
    [
        ({"cache_creation": 700}, (700, 0, 0)),
        (
            {
                "cache_creation": 0,
                "ephemeral_5m_input_tokens": 300,
                "ephemeral_1h_input_tokens": 400,
            },
            (300, 400, 0),
        ),
    ],
)
def test_legacy_and_ttl_usage_do_not_double_count(
    details: dict[str, int], expected: tuple[int, int, int]
) -> None:
    assert cache_write_tokens(details) == expected


@pytest.mark.parametrize(
    "details",
    [
        {"cache_creation": 500, "ephemeral_5m_input_tokens": 300},
        {"cache_creation": -1},
        {"cache_creation": "many"},
    ],
)
def test_unusable_cache_write_counts_are_unpriced(details: dict[str, object]) -> None:
    writes = cache_write_tokens(details)
    assert isinstance(writes, Unpriced)
    assert writes.cause == "bad_usage"


@pytest.mark.parametrize(
    ("model", "cache", "cause"),
    [
        ("claude-opus-5-5", CacheTokens(read=200, write_5m=500, write_1h=400), "bad_usage"),
        ("gpt-6.1-sol", CacheTokens(write_5m=100), "no_cache_write_rate"),
    ],
)
def test_writes_that_cannot_be_priced_are_unpriced(
    model: str, cache: CacheTokens, cause: str, prices: pricing.PriceBook
) -> None:
    priced = quote(model, 1_000, 50, cache, prices=prices)
    assert isinstance(priced, Unpriced)
    assert priced.cause == cause


def test_usage_snapshot_prices_cache_writes_at_actual_served_speed(
    model_catalog: ModelCatalog,
    loguru_records: list[dict[str, Any]],
) -> None:
    message = AIMessage(
        content="answer",
        response_metadata={"speed": "fast"},
        usage_metadata={
            "input_tokens": 1_000,
            "output_tokens": 50,
            "total_tokens": 1_050,
            "input_token_details": {
                "cache_read": 200,
                "cache_creation": 700,
                "ephemeral_5m_input_tokens": 300,
                "ephemeral_1h_input_tokens": 400,
            },
        },
    )
    log_usage_from_message(
        message,
        "claude-opus-5-5-fast",
        options=UsageOptions(priced_at=datetime(2026, 10, 8, tzinfo=UTC)),
        catalog=model_catalog,
        now=datetime(2026, 10, 8, tzinfo=UTC),
    )
    expected = 0.00614 * 2
    snapshot = next(r["extra"] for r in loguru_records if r["extra"].get("event") == "llm_usage")
    assert snapshot["cache_write_5m"] == 300
    assert snapshot["cache_write_1h"] == 400
    assert snapshot["price_write_5m"] == 5 * 2
    assert snapshot["price_write_1h"] == 8 * 2
    assert snapshot["cost_usd"] == pytest.approx(expected)
