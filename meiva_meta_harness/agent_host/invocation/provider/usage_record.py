from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from base.api_contracts.agent_contract import harness_billing_of_source
from base.lm.pricing import CacheTokens, CostQuote, PriceBook, Unpriced, quote
from base.lm.pricing.cache_writes import default_write_ttl, writes_at_ttl
from meiva_meta_harness.domain.model.harness_models import resolve_harness_catalog_model

from .recorded_calls import RecordedCall

type BillingMode = Literal["subscription", "api"]


@dataclass(frozen=True, slots=True)
class HostUsageRow:
    call_id: str
    turn_inbox_id: int
    occurred_at: datetime
    billing_mode: BillingMode
    model: str
    calls: int
    tokens_in: int
    tokens_out: int
    tokens_reasoning: int
    cache_read: int | None
    cache_write_5m: int
    cache_write_1h: int
    cache_write_30m: int
    cost_usd: float | None
    # Why a call priced here has no cost. A harness that priced its own call has already said it.
    unpriced: Unpriced | None = None

    @property
    def priced(self) -> bool:
        return self.cost_usd is not None


def price_usage_row(
    *,
    call_id: str,
    turn_inbox_id: int,
    occurred_at: datetime,
    source: str | None,
    raw_model: str | None,
    calls: int,
    tokens_in: int,
    tokens_out: int,
    tokens_reasoning: int,
    cache_read: int | None,
    cache_write_5m: int,
    cache_write_1h: int,
    cache_write_30m: int,
    prices: PriceBook,
) -> HostUsageRow:
    billing: BillingMode = (
        "subscription" if harness_billing_of_source(source).value == "subscription" else "api"
    )
    resolved_model = (
        resolve_harness_catalog_model(raw_model.strip(), prices)
        if raw_model and raw_model.strip()
        else ""
    )
    at_utc = _utc(occurred_at)
    priced: CostQuote | Unpriced
    if not resolved_model:
        priced = Unpriced("no_price", "the record names no model")
    elif tokens_in <= 0 and tokens_out <= 0:
        priced = Unpriced("no_usage", "the record has no token counts")
    else:
        priced = quote(
            resolved_model,
            tokens_in,
            tokens_out,
            CacheTokens(
                read=cache_read or 0,
                write_5m=cache_write_5m,
                write_1h=cache_write_1h,
                write_30m=cache_write_30m,
            ),
            at=at_utc,
            prices=prices,
        )
    return HostUsageRow(
        call_id=call_id,
        turn_inbox_id=turn_inbox_id,
        occurred_at=at_utc,
        billing_mode=billing,
        model=resolved_model or (raw_model.strip() if raw_model else ""),
        calls=max(1, calls),
        tokens_in=max(0, tokens_in),
        tokens_out=max(0, tokens_out),
        tokens_reasoning=max(0, tokens_reasoning),
        cache_read=None if cache_read is None else max(0, cache_read),
        cache_write_5m=max(0, cache_write_5m),
        cache_write_1h=max(0, cache_write_1h),
        cache_write_30m=max(0, cache_write_30m),
        cost_usd=None if isinstance(priced, Unpriced) else float(priced.exact_usd),
        unpriced=priced if isinstance(priced, Unpriced) else None,
    )


def price_recorded_call(
    call: RecordedCall, *, fallback_model: str | None, now: datetime, prices: PriceBook
) -> HostUsageRow:
    """Price a call an external CLI recorded, at the prices of the time it ran."""
    model = call.model or fallback_model
    resolved = resolve_harness_catalog_model(model, prices) if model else ""
    write_5m, write_1h, write_30m = call.cache_write_5m, call.cache_write_1h, 0
    if call.cache_write:
        write_5m, write_1h, write_30m = writes_at_ttl(
            call.cache_write, default_write_ttl(prices.vendor(resolved))
        )
    return price_usage_row(
        call_id=call.call_id,
        # The record ties a call to its session, not to an inbox row.
        turn_inbox_id=0,
        occurred_at=call.occurred_at or now,
        source=call.harness,
        raw_model=model,
        calls=1,
        tokens_in=call.tokens_in,
        tokens_out=call.tokens_out,
        tokens_reasoning=call.tokens_reasoning,
        cache_read=call.cache_read,
        cache_write_5m=write_5m,
        cache_write_1h=write_1h,
        cache_write_30m=write_30m,
        prices=prices,
    )


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
