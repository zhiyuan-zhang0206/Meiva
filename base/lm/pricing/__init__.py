# meiva:note
# Versioned LLM pricing archive + deterministic quote selection.
#
# ``pricing_catalog_archive.json`` is the only place a price is written. It preserves
# effective intervals, input-token tiers, recurring UTC windows, and provenance.
# ``load_price_book`` (``base.lm.pricing.archive``) is the one lookup every reader uses:
# the Meiva Harness catalog and the Host's accounting quote from the same entries.
# ``quote`` returns the selected rates with their cost atomically, and
# ``cost_usd`` remains the compatibility surface for existing readers. Schema v2
# requires each catalog entry to identify its vendor; the cross-line contract
# lives in ``pricing_catalog_schema.md``.
#
# ## Cache hit vs miss must be computed separately
#
# Cache-hit input can be 30-120x cheaper than cache-miss input; in
# multi-turn re-send same prefix the actual cache hit rate can be ~98%.
# Using a 2-tuple (in, out) computes the entire `in` at cache-miss rate
# and overestimates total cost by 30-50x — history: the same bug in
# a batch run once reported $56.38 for a 30-case
# SWE-bench, actual was $0.8. So the
# legacy price tuple is `(cache_miss, cache_hit, out)` USD/M; optional cache-write
# rates separately price creation by TTL without changing that tuple.
#
# Every model entry carries its own official source URL and verification date.
# Providers with machine-readable pricing can be reconciled by adapters; providers
# without one remain reviewed catalog updates. Runtime never scrapes pricing pages.
#
# ## DeepSeek reasoning tokens
#
# DeepSeek's reasoning tokens count into output — billed at the merged
# output rate; no separation between reasoning vs answer
# (usage_metadata reports separately but the underlying rate is the
# same).
#
# ## Qwen: flat tiers only, and never derive a USD rate
#
# A tier boundary here is an exact token count and the catalog validates gapless
# coverage, but Alibaba's docs express Qwen boundaries only as `Input<=256k` /
# `256k<Input<=1m` — the token value of "256K" is published nowhere. Guessing
# 262,144 against 256,000 misprices ~3x in the band between them, so a
# length-tiered Qwen must not be registered off the docs website alone. All
# three registered models sidestep this: an account's own `GET /api/v1/models`
# reports `"range_name": "Default"` for each, i.e. a single flat tier with no
# boundary to guess. That endpoint, not the docs prose, is the authority on
# tiering.
#
# **Do not convert CNY prices.** Alibaba publishes USD per model rather than
# converting at one rate, and the implied rates diverge — qwen3.8-max's USD works
# out to ~7.27 CNY/USD while qwen3.8-27b's is ~7.08. Deriving 27b from its CNY
# figures at max's rate produced 0.4125/1.65/0.0825 against the published
# 0.424/1.696/0.085, a ~3% error baked permanently into every cost row. Read the
# model page's own USD column.
#
# Rates are also region-specific, and the endpoint is configurable
# (`DASHSCOPE_BASE_URL`): these entries are Beijing, and Singapore prices the
# same models differently (qwen3.8-max $2.00/$0.25/$6.00 against Beijing's
# $1.65/$0.206/$4.951). Repointing the base URL at another region means
# re-checking this catalog, not just the URL.
#
# ## qwen3.8-flash uses published Beijing USD
#
# The Model Studio EN model page for qwen3.8-flash landed (checked 2026-09-02)
# and publishes the Beijing USD column: $0.113 / $0.014 / $0.382. The catalog
# now uses those figures rather than QwenCloud's $0.16 / $0.016 / $0.47, which
# tracked the Singapore column and overstated Beijing cost. This is a published
# USD column, not a CNY conversion, so the no-conversion rule above remains
# intact.

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.pricing.catalog import (
    CacheTokens,
    CostQuote,
    ModelPrice,
    Rates,
    parse_catalog,
    rates_at,
)

__all__ = [
    "CacheTokens",
    "CostQuote",
    "ModelPrice",
    "PriceBook",
    "Rates",
    "cost_usd",
    "parse_archive",
    "parse_catalog",
    "quote",
    "rates_at",
]


def parse_archive(data: bytes) -> dict[str, ModelPrice]:
    raw = object_of(json.loads, data.decode("utf-8"))
    if not is_object_dict(raw):
        raise TypeError(f"pricing catalog archive must be a JSON object, got {type(raw).__name__}")
    return parse_catalog(raw)


class PriceBook:
    """The archive's prices by model id; a key ending in ``*`` prices every id with that prefix."""

    def __init__(self, archive: Mapping[str, ModelPrice]) -> None:
        self.entries: Mapping[str, ModelPrice] = MappingProxyType(dict(archive))

    def _entry(self, model: str) -> ModelPrice | None:
        entry = self.entries.get(model)
        if entry is not None:
            return entry
        return next(
            (
                price
                for key, price in self.entries.items()
                if key.endswith("*") and model.startswith(key[:-1])
            ),
            None,
        )

    def __contains__(self, model: object) -> bool:
        return isinstance(model, str) and self._entry(model) is not None

    def vendor(self, model: str) -> str | None:
        entry = self._entry(model)
        return None if entry is None else entry.vendor

    def rates_at(
        self,
        model: str,
        at: datetime | None = None,
        input_tokens: int | None = None,
    ) -> Rates | None:
        if input_tokens is not None and input_tokens < 0:
            raise ValueError("input_tokens must be non-negative")
        instant = _aware_utc(at)
        entry = self._entry(model)
        if entry is None:
            return None
        return entry.rates_at(instant, input_tokens)


def _aware_utc(instant: datetime | None) -> datetime | None:
    if instant is None:
        return None
    if instant.utcoffset() is None:
        raise ValueError("pricing instant must be timezone-aware")
    return instant.astimezone(UTC)


def quote(
    model: str,
    tok_in: int | None,
    tok_out: int | None,
    tok_cached: int | CacheTokens | None = None,
    *,
    at: datetime | None = None,
    prices: PriceBook,
) -> CostQuote | None:
    """Price one call, with cache reads/writes included in total input.

    When `tok_cached=None`, fall back to 0 (treats all as cache miss,
    overestimate but safe); for callers with only old `(in, out)`
    data. Unknown tokens, models, or effective intervals return ``None``.
    """
    if tok_in is None or tok_out is None:
        return None
    cache = (
        tok_cached
        if isinstance(tok_cached, CacheTokens)
        else CacheTokens(read=0 if tok_cached is None else tok_cached)
    )
    writes = (cache.write_5m, cache.write_1h, cache.write_30m)
    if min(tok_in, tok_out, cache.read, *writes) < 0 or cache.read + sum(writes) > tok_in:
        raise ValueError("token counts must be non-negative and cached tokens cannot exceed input")
    selected = rates_at(model, at, tok_in, prices=prices)
    if selected is None:
        return None
    write_rates = (selected.cache_write_5m, selected.cache_write_1h, selected.cache_write_30m)
    if any(count and rate is None for count, rate in zip(writes, write_rates, strict=True)):
        return None
    cache_miss = tok_in - cache.read - sum(writes)
    cost = (
        cache_miss * selected.cache_miss
        + cache.read * selected.cache_hit
        + tok_out * selected.output
        + sum(count * (rate or 0) for count, rate in zip(writes, write_rates, strict=True))
    ) / 1_000_000
    exact = _exact_cost(
        (cache_miss, cache.read, tok_out, *writes), (*selected.as_tuple(), *write_rates)
    )
    return CostQuote(cost_usd=cost, rates=selected, exact_usd=exact)


def _exact_cost(quantities: tuple[int, ...], rates: tuple[float | None, ...]) -> Decimal:
    return sum(
        (count * Decimal(str(rate or 0)) for count, rate in zip(quantities, rates, strict=True)),
        Decimal(0),
    ).scaleb(-6)


def cost_usd(
    model: str,
    tok_in: int | None,
    tok_out: int | None,
    tok_cached: int | CacheTokens | None = None,
    *,
    at: datetime | None = None,
    prices: PriceBook,
) -> float | None:
    """Compatibility wrapper returning only ``quote(...).cost_usd``.

    The original four positional arguments retain their meaning. ``at`` is an
    optional keyword-only extension for deterministic historical/boundary
    pricing; omitting it selects the schedule at the current UTC instant.
    """
    priced = quote(
        model,
        tok_in,
        tok_out,
        tok_cached,
        at=at,
        prices=prices,
    )
    return priced.cost_usd if priced is not None else None
