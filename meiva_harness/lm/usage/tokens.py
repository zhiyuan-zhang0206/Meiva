"""Read what a provider reported about one call. A figure that cannot be read makes the call
unpriced; it never raises and never passes for a zero."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Literal

from langchain_core.messages import AIMessage

from base.host.boundary.json_values import is_object_dict, token_count
from base.lm.pricing import Unpriced
from base.lm.pricing.cache_writes import cache_write_tokens


@dataclass(frozen=True, slots=True)
class ReportedUsage:
    """The counts that could be read, and why they do not add up to a price if they do not."""

    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int | None = None
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    cache_write_30m: int = 0
    unpriced: Unpriced | None = None


def _cache_reads(details: Mapping[str, object]) -> dict[str, int | None]:
    # meiva:note
    # A provider without cache metering reports no such key; that is N/A, not a zero.
    return {
        key: 0 if value is None else token_count(value)
        for key, value in details.items()
        if key == "cache_read" or key.endswith("_cache_read")
    }


def reported_usage(msg: AIMessage, *, default_ttl: Literal["5m", "30m"]) -> ReportedUsage:
    usage: Mapping[str, object] = {**(msg.usage_metadata or {})}
    if not usage:
        return ReportedUsage(unpriced=Unpriced("no_usage", "the provider reported no usage"))
    raw_details = usage.get("input_token_details")
    details = raw_details if is_object_dict(raw_details) else {}
    reads = _cache_reads(details)
    totals = {key: token_count(usage.get(key)) for key in ("input_tokens", "output_tokens")}
    counted = ReportedUsage(
        tokens_in=totals["input_tokens"] or 0,
        tokens_out=totals["output_tokens"] or 0,
        cache_read=sum(filter(None, reads.values())) if reads else None,
    )
    writes = cache_write_tokens(details, default_ttl=default_ttl)
    if isinstance(writes, Unpriced):
        return replace(counted, unpriced=writes)
    write_5m, write_1h, write_30m = writes
    unreadable = [key for key, count in (totals | reads).items() if count is None]
    return replace(
        counted,
        cache_write_5m=write_5m,
        cache_write_1h=write_1h,
        cache_write_30m=write_30m,
        unpriced=Unpriced("bad_usage", f"no token count in {', '.join(unreadable)}")
        if unreadable
        else None,
    )
