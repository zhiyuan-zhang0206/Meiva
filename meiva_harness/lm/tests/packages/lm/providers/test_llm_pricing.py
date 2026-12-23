"""cost_usd pricing-table regression lock.

The dashboard / inspector / metrics costs all flow through cost_usd against
the supplied PriceBook, so a wrong rate or a dropped model silently mis-bills every
view. These pin period and tier selection, input validation and the unknown-model
contract (None, not a fabricated $0).
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest

from base.lm import pricing
from base.lm.pricing import (
    CostQuote,
    Rates,
    cost_usd,
    parse_catalog,
    quote,
    rates_at,
)
from base.paths import meiva_home
from meiva_harness.lm.providers.registry import build_model_catalog

_M = 1_000_000


def _pricing_catalog_raw() -> dict[str, Any]:
    return cast(
        dict[str, Any],
        json.loads(Path(pricing.__file__).with_name("pricing_catalog_archive.json").read_text()),
    )


def _pricing_catalog_models(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    models = raw["models"]
    assert isinstance(models, dict)
    return cast(dict[str, dict[str, Any]], models)


@pytest.fixture
def deepseek_archive_catalog() -> pricing.PriceBook:
    """Route explicit DeepSeek history checks through the archived periods."""
    return pricing.PriceBook(parse_catalog(_pricing_catalog_raw()))


@pytest.fixture
def gemini_archive_catalog() -> pricing.PriceBook:
    """Route explicit Gemini period/tier history checks through the archive."""
    return pricing.PriceBook(parse_catalog(_pricing_catalog_raw()))


def test_parse_catalog_v2_rejects_a_missing_vendor() -> None:
    raw = copy.deepcopy(_pricing_catalog_raw())
    raw["schema_version"] = 2
    models = _pricing_catalog_models(raw)
    entry = models["gemini-embedding-2"]
    entry.pop("vendor", None)

    with pytest.raises(RuntimeError, match=r"gemini-embedding-2"):
        parse_catalog(raw)


def test_cost_usd_unknown_model_is_none() -> None:
    """A model absent from the supplied PriceBook returns None (unpriced), never a
    fabricated $0 — the caller counts it as unpriced rather than free."""
    prices = build_model_catalog(home=meiva_home()).prices
    assert cost_usd("no-such-model", 1000, 1000, 0, prices=prices) is None


def test_cost_usd_none_tokens_is_none() -> None:
    prices = build_model_catalog(home=meiva_home()).prices
    assert cost_usd("gpt-5.6-sol", None, None, None, prices=prices) is None


def test_deepseek_v4_effective_interval_boundary(
    deepseek_archive_catalog: pricing.PriceBook,
) -> None:
    """The new schedule starts at one exact instant: [from, until)."""
    before = datetime(2026, 8, 16, 15, 59, 59, 999999, tzinfo=UTC)
    cutover = datetime(2026, 8, 16, 16, 0, tzinfo=UTC)

    assert rates_at("deepseek-v4-pro", before, _M, prices=deepseek_archive_catalog) == Rates(
        0.435, 0.003625, 0.87
    )
    assert rates_at("deepseek-v4-pro", cutover, _M, prices=deepseek_archive_catalog) == Rates(
        0.66, 0.022, 1.98
    )


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (datetime(2026, 8, 17, 1, 0, tzinfo=UTC), Rates(1.32, 0.044, 3.96)),
        (datetime(2026, 8, 17, 4, 0, tzinfo=UTC), Rates(0.66, 0.022, 1.98)),
    ],
)
def test_deepseek_v4_utc_peak_window_boundaries(
    at: datetime, expected: Rates, deepseek_archive_catalog: pricing.PriceBook
) -> None:
    """Daily peak windows are [01:00,04:00) and [06:00,10:00) UTC."""
    assert rates_at("deepseek-v4-pro", at, _M, prices=deepseek_archive_catalog) == expected


def test_peak_windows_normalize_an_aware_non_utc_instant(
    deepseek_archive_catalog: pricing.PriceBook,
) -> None:
    utc_plus_8 = timezone(timedelta(hours=8))
    at = datetime(2026, 8, 17, 9, 0, tzinfo=utc_plus_8)
    # Keep the test's offset explicit without relying on the machine timezone:
    # 09:00+08:00 is the inclusive 01:00 UTC peak boundary.
    assert at.utcoffset() == timedelta(hours=8)
    assert rates_at("deepseek-v4-flash", at, _M, prices=deepseek_archive_catalog) == Rates(
        0.44, 0.014, 1.32
    )


def test_input_token_tier_boundary_is_inclusive(gemini_archive_catalog: pricing.PriceBook) -> None:
    at = datetime(2026, 8, 18, tzinfo=UTC)
    assert rates_at("gemini-3.1-pro-preview", at, 200_000, prices=gemini_archive_catalog) == Rates(
        2.0, 0.2, 12.0
    )
    assert rates_at("gemini-3.1-pro-preview", at, 200_001, prices=gemini_archive_catalog) == Rates(
        4.0, 0.4, 18.0
    )


def test_quote_returns_cost_and_the_exact_selected_rates(
    deepseek_archive_catalog: pricing.PriceBook,
) -> None:
    at = datetime(2026, 8, 17, 1, 0, tzinfo=UTC)
    result = quote("deepseek-v4-pro", _M, _M, _M, at=at, prices=deepseek_archive_catalog)

    assert result is not None
    assert result == CostQuote(cost_usd=4.004, rates=Rates(1.32, 0.044, 3.96))
    assert (
        cost_usd("deepseek-v4-pro", _M, _M, _M, at=at, prices=deepseek_archive_catalog)
        == result.cost_usd
    )


def test_rates_at_rejects_a_naive_instant() -> None:
    prices = build_model_catalog(home=meiva_home()).prices
    with pytest.raises(ValueError, match="timezone-aware"):
        rates_at(
            "deepseek-v4-pro", datetime.fromisoformat("2026-08-17T01:00:00"), _M, prices=prices
        )


@pytest.mark.parametrize(
    ("tok_in", "tok_out", "tok_cached"),
    [(-1, 0, 0), (10, 0, 11)],
)
def test_quote_rejects_impossible_token_usage(tok_in: int, tok_out: int, tok_cached: int) -> None:
    prices = build_model_catalog(home=meiva_home()).prices
    with pytest.raises(ValueError, match="token"):
        quote("gpt-5.6-sol", tok_in, tok_out, tok_cached, prices=prices)
