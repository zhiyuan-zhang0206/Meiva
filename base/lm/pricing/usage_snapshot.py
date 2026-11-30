# meiva:link base/lm/usage/README.md

from dataclasses import dataclass, replace
from datetime import datetime

from pydantic import TypeAdapter

from base.api_contracts.usage import UsageLedger, UsageLedgerEntry
from base.lm.pricing import CacheTokens, ModelPrice, PriceBook, quote


@dataclass(frozen=True, slots=True)
class UsagePricing:
    occurred_at: datetime
    priced_at: datetime
    machine: str
    cluster: str
    model: str
    price: ModelPrice | None
    plugin_price: bool
    provider: str | None = None

    @classmethod
    def capture(
        cls, model: str, prices: PriceBook, ledger: UsageLedger, now: datetime, priced_at: datetime
    ) -> "UsagePricing":
        return cls(
            now,
            priced_at,
            ledger.machine(),
            ledger.cluster,
            model,
            prices.plugin.get(model) or prices.archive.get(model),
            model in prices.plugin,
        )

    @property
    def prices(self) -> PriceBook:
        entries = {} if self.price is None else {self.model: self.price}
        return PriceBook({}, entries) if self.plugin_price else PriceBook(entries, {})

    def encode(self) -> str:
        return _PRICING.dump_json(self).decode()

    @classmethod
    def decode(cls, value: str) -> "UsagePricing":
        return _PRICING.validate_json(value)

    def apply(self, entry: UsageLedgerEntry) -> UsageLedgerEntry:
        prices = self.prices
        priced = quote(
            entry.model,
            entry.tokens_in,
            entry.tokens_out,
            CacheTokens(
                read=entry.cache_read or 0,
                write_5m=entry.cache_write_5m or 0,
                write_1h=entry.cache_write_1h or 0,
                write_30m=entry.cache_write_30m or 0,
            ),
            at=self.priced_at,
            prices=prices,
        )
        if priced is None:
            return replace(entry, cost_usd=None, price_snapshot={}, price_source=None)
        rates = priced.rates
        snapshot: dict[str, float | str] = {
            "price_miss": rates.cache_miss,
            "price_hit": rates.cache_hit,
            "price_out": rates.output,
            "priced_at": self.priced_at.isoformat(),
        }
        for key, value in (
            ("price_write_5m", rates.cache_write_5m),
            ("price_write_1h", rates.cache_write_1h),
            ("price_write_30m", rates.cache_write_30m),
        ):
            if value is not None:
                snapshot[key] = value
        if (provenance := prices.provenance(entry.model)) is not None:
            snapshot["source_url"], snapshot["source_checked_at"] = provenance
        return replace(
            entry, cost_usd=priced.exact_usd, price_snapshot=snapshot, price_source="live"
        )


_PRICING = TypeAdapter(UsagePricing)
