"""Which cache-write lifetimes each vendor sells, and the one it uses when none is stated."""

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
        "grok": frozenset(),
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
