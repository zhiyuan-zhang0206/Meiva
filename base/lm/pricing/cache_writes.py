"""Normalize provider cache-creation usage without counting tokens twice."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

CacheWriteClass = Literal["5m", "1h", "30m"]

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


def _count(details: Mapping[str, object], key: str) -> int:
    count = details.get(key)
    if count is None:
        return 0
    if isinstance(count, bool) or not isinstance(count, int):
        raise TypeError("cache-write token counts must be integers")
    if count < 0:
        raise ValueError("cache-write token counts must be non-negative")
    return count


def cache_write_tokens(
    details: Mapping[str, object], *, default_ttl: Literal["5m", "30m"] = "5m"
) -> tuple[int, int, int]:
    # meiva:note
    # LangChain can clear the aggregate after copying the TTL breakdown; never
    # add both. OpenAI Responses uses a 30-minute default and may prefix its
    # aggregate with the served service tier.
    # meiva:link base/lm/pricing/docs/pricing.md
    generic = sum(
        _count(details, key)
        for key in details
        if key == "cache_creation" or key.endswith("_cache_creation")
    )
    five = _count(details, "ephemeral_5m_input_tokens")
    hour = _count(details, "ephemeral_1h_input_tokens")
    if five + hour:
        if generic not in (0, five + hour):
            raise ValueError("cache-creation total disagrees with its TTL breakdown")
        return five, hour, 0
    return (0, 0, generic) if default_ttl == "30m" else (generic, 0, 0)
