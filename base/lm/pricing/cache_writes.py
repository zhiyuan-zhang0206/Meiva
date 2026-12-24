"""Normalize provider cache-creation usage without counting tokens twice."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from base.host.boundary.json_values import token_count
from base.lm.pricing.catalog import Unpriced

CacheWriteClass = Literal["5m", "1h", "30m"]

_TTL_KEYS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")

# meiva:link base/lm/pricing/docs/cache-writes.md
VENDOR_CACHE_WRITES: Mapping[str, frozenset[CacheWriteClass]] = MappingProxyType(
    {
        "alibaba": frozenset(),
        "anthropic": frozenset({"5m", "1h"}),
        "baseten": frozenset(),
        "deepseek": frozenset(),
        "google": frozenset(),
        "liquid": frozenset(),
        "local": frozenset(),
        "moonshot": frozenset({"5m", "1h"}),
        "nace": frozenset(),
        "openai": frozenset({"30m"}),
        "typesafe": frozenset(),
        "xiaomi": frozenset(),
        "zhipu": frozenset(),
    }
)


def default_write_ttl(vendor: str | None) -> Literal["5m", "30m"]:
    return (
        "30m"
        if vendor is not None and VENDOR_CACHE_WRITES.get(vendor) == frozenset({"30m"})
        else "5m"
    )


def writes_at_ttl(count: int, ttl: Literal["5m", "30m"]) -> tuple[int, int, int]:
    """The (5m, 1h, 30m) partition of writes reported without a lifetime."""
    return (0, 0, count) if ttl == "30m" else (count, 0, 0)


def cache_write_tokens(
    details: Mapping[str, object], *, default_ttl: Literal["5m", "30m"] = "5m"
) -> tuple[int, int, int] | Unpriced:
    # meiva:note
    # LangChain can clear the aggregate after copying the TTL breakdown; never
    # add both. OpenAI Responses uses a 30-minute default and may prefix its
    # aggregate with the served service tier.
    # meiva:link base/lm/pricing/docs/pricing.md
    counts: dict[str, int] = {}
    for key, value in details.items():
        if key in _TTL_KEYS or key == "cache_creation" or key.endswith("_cache_creation"):
            count = 0 if value is None else token_count(value)
            if count is None:
                return Unpriced("bad_usage", f"{key} is not a token count: {value!r}")
            counts[key] = count
    five, hour = (counts.pop(key, 0) for key in _TTL_KEYS)
    generic = sum(counts.values())
    if not five + hour:
        return writes_at_ttl(generic, default_ttl)
    if generic not in (0, five + hour):
        return Unpriced(
            "bad_usage",
            f"cache_creation={generic} disagrees with its lifetimes: 5m={five} 1h={hour}",
        )
    return five, hour, 0
