from __future__ import annotations

from enum import IntEnum

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt


class StatsWindowHours(IntEnum):
    M5 = 0
    H1 = 1
    H6 = 6
    H24 = 24
    D3 = 72
    D7 = 168
    D30 = 720


class StatsTokens(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": (
                "`/api/stats/dashboard` token sub-section — windowed LLM usage aggregation.\n"
                "\n"
                "`cache_hit_pct` uses only input with cache metering, rounded to 2 decimals;\n"
                "nonzero input with no cache metering produces null.\n"
                "input=0 degrades to 0 to avoid div-by-zero."
            )
        },
    )

    input: NonNegativeInt
    output: NonNegativeInt
    cache_read: NonNegativeInt
    cache_hit_pct: float | None = Field(ge=0, le=100)


class AgentCost(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": (
                "Usage-time price and reported tokens for one agent over the requested window."
            )
        },
    )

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


class AgentInspectStatistics(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": (
                "Window-dependent usage of one agent, read from the usage ledger.\n"
                "\n"
                "``window_hours`` identifies the requested view; ``applied_window_hours`` echoes the "
                "served hour window."
            )
        },
    )

    agent_id: int
    window_hours: StatsWindowHours | None = None
    applied_window_hours: int | None = None
    cost: AgentCost
