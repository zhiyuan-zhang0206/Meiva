from __future__ import annotations

from datetime import UTC, datetime

from base.lm.pricing import (
    CacheTokens,
    CostQuote,
    Rates,
    quote,
    rates_at,
)
from base.paths import meiva_home
from meiva_harness.lm.providers.registry import build_model_catalog

# meiva:note
# Tree scan: these pin rates in the pricing archive, so the PR selector runs this file in every
# subset (an archive-only edit selects nothing else).
# meiva:link base/lm/pricing/docs/pricing.md

_FUTURE = datetime(2027, 1, 5, tzinfo=UTC)


def test_haiku_5_5_whole_request_price_boundary_includes_cached_input() -> None:
    model_catalog = build_model_catalog(home=meiva_home())
    low = Rates(0.10, 0.01, 0.50, cache_write_5m=0.125, cache_write_1h=0.20)
    high = Rates(0.50, 0.05, 2.50, cache_write_5m=0.625, cache_write_1h=1.0)
    assert rates_at("claude-haiku-5-5", _FUTURE, 100_000, prices=model_catalog.prices) == low
    assert rates_at("claude-haiku-5-5", _FUTURE, 100_001, prices=model_catalog.prices) == high
    for total, rates in ((100_000, low), (100_001, high)):
        expected = (
            (total - 90_000) * rates.cache_miss
            + 80_000 * rates.cache_hit
            + 5_000 * (rates.cache_write_5m or 0)
            + 5_000 * (rates.cache_write_1h or 0)
            + 1_000 * rates.output
        ) / 1_000_000
        priced = quote(
            "claude-haiku-5-5",
            total,
            1_000,
            CacheTokens(read=80_000, write_5m=5_000, write_1h=5_000),
            at=_FUTURE,
            prices=model_catalog.prices,
        )
        assert isinstance(priced, CostQuote)
        assert (priced.cost_usd, priced.rates) == (expected, rates)
