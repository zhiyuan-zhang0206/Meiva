from datetime import timedelta
from enum import IntEnum

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt


# meiva:note
# Whitelisted `?hours=` windows for stats, inspect, and fleet — 0 = last 5 minutes,
# 1h / 6h / 24h / 3d / 7d / 30d. An `IntEnum` (rather than `int` + range check) makes
# FastAPI 422 any non-whitelisted value instead of aggregating an arbitrary window, while
# coercing string query params that `Literal[1, 6, ...]` would reject.
# meiva:link gateway/cluster/docs/ops-surfaces.md
class StatsWindowHours(IntEnum):
    M5 = 0
    H1 = 1
    H6 = 6
    H24 = 24
    D3 = 72
    D7 = 168
    D30 = 720


def window_delta(hours: StatsWindowHours) -> timedelta:
    return timedelta(minutes=5) if hours == StatsWindowHours.M5 else timedelta(hours=int(hours))


class StatsTokens(BaseModel):
    """`/api/stats/dashboard` token sub-section — windowed LLM usage aggregation.

    `cache_hit_pct` uses only input with cache metering, rounded to 2 decimals;
    nonzero input with no cache metering produces null.
    input=0 degrades to 0 to avoid div-by-zero."""

    model_config = ConfigDict(frozen=True)

    input: NonNegativeInt
    output: NonNegativeInt
    cache_read: NonNegativeInt
    cache_hit_pct: float | None = Field(ge=0, le=100)


class AgentCost(BaseModel):
    """Usage-time price and reported tokens for one agent over the requested window."""

    model_config = ConfigDict(frozen=True)

    cost_usd: float = Field(ge=0)
    cost_usd_api: float = Field(
        ge=0, description="API calls valued at their usage-time USD list prices."
    )
    cost_usd_subscription: float = Field(
        ge=0,
        description=(
            "List value the calls a subscription covered would have cost; not money owed."
        ),
    )
    unpriced_calls: NonNegativeInt
    unpriced_calls_api: NonNegativeInt = Field(
        description="Metered calls with no usage-time price snapshot; they contribute 0."
    )
    unpriced_calls_subscription: NonNegativeInt = Field(
        description=(
            "Subscription-covered calls with no usage-time price snapshot; they contribute 0."
        ),
    )
    llm_calls: NonNegativeInt
    incomplete_usage_reports: NonNegativeInt = 0
    tokens_in: NonNegativeInt
    tokens_out: NonNegativeInt
    tokens_cached: NonNegativeInt
    tokens_reasoning: NonNegativeInt
    cache_hit_pct: float | None = Field(ge=0, le=100)
