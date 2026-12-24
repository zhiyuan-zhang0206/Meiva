"""One checked reading of the token counts a model call reports.

Whoever holds a report (a chat reply, a CLI's record row) names its counts here once. From then on
the figures are a `UsageReading`, which nobody has to check again, or an `Unpriced` that says why
there are none. A report is read whole or not at all: a count that is missing, malformed or
contradicted by another leaves no figure to trust.
"""

from dataclasses import dataclass, replace
from typing import Literal

from base.host.boundary.json_values import token_count
from base.lm.pricing import CacheTokens, Unpriced


@dataclass(frozen=True, slots=True)
class UsageReading:
    """`tokens_in` includes cache reads and writes. `cache_read` is None without cache metering."""

    tokens_in: int = 0
    tokens_out: int = 0
    tokens_reasoning: int = 0
    cache_read: int | None = None
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    # Cache writes reported without a lifetime.
    cache_write: int = 0

    def cache_tokens(self, default_ttl: Literal["5m", "30m"]) -> CacheTokens:
        """The cache part, with writes of no stated lifetime at `default_ttl`."""
        half_hour = default_ttl == "30m"
        return CacheTokens(
            read=self.cache_read or 0,
            write_5m=self.cache_write_5m + (0 if half_hour else self.cache_write),
            write_1h=self.cache_write_1h,
            write_30m=self.cache_write if half_hour else 0,
        )


# What the books show for a call without a reading. Its `Unpriced` says that these are no counts.
NO_READING = UsageReading()


def added(base: object, *more: object) -> int | None:
    """`base` with the parts a report keeps apart from it. A part can be absent, `base` cannot."""
    counts = [token_count(base), *(0 if part is None else token_count(part) for part in more)]
    known = [count for count in counts if count is not None]
    return sum(known) if len(known) == len(counts) else None


@dataclass(frozen=True, slots=True)
class ReportedCounts:
    """What a report gives for each count, unchecked. `cache_write` is the total of all writes, or
    those without a lifetime when no lifetime is given."""

    tokens_in: object
    tokens_out: object
    tokens_reasoning: object = None
    cache_read: object = None
    cache_write_5m: object = None
    cache_write_1h: object = None
    cache_write: object = None


def _counts(given: ReportedCounts) -> dict[str, int | None]:
    optional = {
        "tokens_reasoning": given.tokens_reasoning,
        "cache_read": given.cache_read,
        "cache_write_5m": given.cache_write_5m,
        "cache_write_1h": given.cache_write_1h,
        "cache_write": given.cache_write,
    }
    return {
        "tokens_in": token_count(given.tokens_in),
        "tokens_out": token_count(given.tokens_out),
    } | {name: 0 if value is None else token_count(value) for name, value in optional.items()}


def _contradictory(reading: UsageReading) -> bool:
    timed = reading.cache_write_5m + reading.cache_write_1h
    if timed and reading.cache_write not in (0, timed):
        return True
    return (reading.cache_read or 0) + max(timed, reading.cache_write) > reading.tokens_in


def read_usage(report: object, given: ReportedCounts) -> UsageReading | Unpriced:
    """The reading of the counts `given` in `report`. The report itself is kept for the reason."""
    counts = _counts(given)
    read = {name: count for name, count in counts.items() if count is not None}
    if len(read) < len(counts):
        unreadable = ", ".join(name for name in counts if name not in read)
        return Unpriced("bad_usage", f"no token count for {unreadable}: {report!r}")
    reading = UsageReading(
        tokens_in=read["tokens_in"],
        tokens_out=read["tokens_out"],
        tokens_reasoning=read["tokens_reasoning"],
        cache_read=None if given.cache_read is None else read["cache_read"],
        cache_write_5m=read["cache_write_5m"],
        cache_write_1h=read["cache_write_1h"],
        cache_write=read["cache_write"],
    )
    if not reading.tokens_in and not reading.tokens_out:
        return Unpriced("no_usage", f"the report counts no tokens: {report!r}")
    if _contradictory(reading):
        return Unpriced("bad_usage", f"contradictory token counts: {report!r}")
    timed = reading.cache_write_5m or reading.cache_write_1h
    return replace(reading, cache_write=0) if timed else reading
