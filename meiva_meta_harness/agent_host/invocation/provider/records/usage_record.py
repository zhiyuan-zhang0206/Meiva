from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from base.api_contracts.agent_contract import harness_billing_of_source
from base.lm.pricing import CostQuote, PriceBook, Unpriced, quote
from base.lm.pricing.cache_writes import default_write_ttl
from base.lm.usage.reading import NO_READING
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


def price_recorded_call(
    call: RecordedCall, *, fallback_model: str | None, now: datetime, prices: PriceBook
) -> HostUsageRow:
    """Price a call an external CLI recorded, at the prices of the time it ran."""
    named = (call.model or fallback_model or "").strip()
    resolved = resolve_harness_catalog_model(named, prices) if named else ""
    at_utc = _utc(call.occurred_at or now)
    usage = NO_READING if isinstance(call.usage, Unpriced) else call.usage
    cache = usage.cache_tokens(default_write_ttl(prices.vendor(resolved)))
    priced: CostQuote | Unpriced
    if isinstance(call.usage, Unpriced):
        priced = call.usage
    elif not resolved:
        priced = Unpriced("no_price", "the record names no model")
    else:
        priced = quote(resolved, usage.tokens_in, usage.tokens_out, cache, at=at_utc, prices=prices)
    subscription = harness_billing_of_source(call.harness).value == "subscription"
    return HostUsageRow(
        call_id=call.call_id,
        # The record ties a call to its session, not to an inbox row.
        turn_inbox_id=0,
        occurred_at=at_utc,
        billing_mode="subscription" if subscription else "api",
        model=resolved or named,
        calls=1,
        tokens_in=usage.tokens_in,
        tokens_out=usage.tokens_out,
        tokens_reasoning=usage.tokens_reasoning,
        cache_read=usage.cache_read,
        cache_write_5m=cache.write_5m,
        cache_write_1h=cache.write_1h,
        cache_write_30m=cache.write_30m,
        cost_usd=None if isinstance(priced, Unpriced) else float(priced.exact_usd),
        unpriced=priced if isinstance(priced, Unpriced) else None,
    )


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
