"""Independent live state and evidence-bearing persisted agent statistics."""

from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
)

from base.agents.observation.evidence import AgentObservation
from base.agents.observation.roster import MeivaWorker
from base.api_contracts.agent_contract import Harness, LivenessState
from gateway.schemas.placement import PlacementStatus
from gateway.schemas.stats import StatsWindowHours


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


class InspectorScheduleInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int | None = None
    external_id: str | None = None
    source: Literal["platform", "harness"] = "platform"
    harness: Harness | None = None
    name: str
    enabled: bool
    status: str
    trigger_kind: Literal["at", "cron", "every"]
    cron_expr: str | None = None
    interval_seconds: int | None = None
    run_at: datetime | None = None
    next_launch_at: datetime | None = None
    owner_agent_id: int | None = None
    created_by_agent_id: int | None = None
    machine: str
    placement_status: PlacementStatus = "ok"
    placement_reason: str | None = None


class BackgroundTask(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: str = Field(pattern=r"^(?:shell|harness):[A-Za-z0-9_.:-]{1,128}$")
    kind: Literal["shell"]
    source: Literal["platform", "harness"] = "platform"
    harness: Harness | None = None
    status: Literal["running"]
    label: str | None
    started_at: datetime | None = None
    inspectable: bool
    uptime_seconds: NonNegativeInt | None = None
    shell_session_id: NonNegativeInt | None = None
    expires_at: datetime | None = None


class InspectorBackgroundWork(BaseModel):
    model_config = ConfigDict(frozen=True)

    tasks: list[BackgroundTask]
    meiva_workers: list[MeivaWorker] = Field(default_factory=list)
    shells_available: bool


class BackgroundTaskUnavailable(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["unavailable"] = "unavailable"
    reason: Literal["expired", "offline"]


class ShellTaskDetail(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["shell"] = "shell"
    task: BackgroundTask
    shell_session_id: NonNegativeInt


class AgentInspectLive(BaseModel):
    """GET /api/agents/{id}/inspect/live response — the inspector's cheap,
    window-independent skeleton.

    Every field reflects database or runner state. The response omits
    cost, stats, TPS, and activity so switching agents does not wait for the
    expensive event-history aggregate fan-out.
    """

    model_config = ConfigDict(frozen=True)

    agent_id: int
    machine: str
    status: str
    liveness_state: LivenessState
    last_probe_at: datetime | None = None
    observation: AgentObservation | None = None
    spawned_at: datetime
    background_work: InspectorBackgroundWork
    schedules: list[InspectorScheduleInfo] = Field(default_factory=list[InspectorScheduleInfo])
    config_overlay: dict[str, object]


class AgentInspectStatistics(BaseModel):
    """Window-dependent usage of one agent, read from the usage ledger.

    ``window_hours`` identifies the requested view; ``applied_window_hours`` echoes the served
    hour window. Current state belongs exclusively to ``AgentInspectLive``.
    """

    model_config = ConfigDict(frozen=True)

    agent_id: int
    window_hours: StatsWindowHours | None = None
    applied_window_hours: int | None = None
    cost: AgentCost


class NeighborRow(BaseModel):
    """One row in the GET /api/agents/{id}/neighbors result — a neighbor in
    `neighbors` or an ancestor in `ancestors`."""

    model_config = ConfigDict(frozen=True)

    agent_id: int
    label: str | None
    status: str
    # Hops from the queried agent: out along ties for `neighbors`, up the
    # spawn chain for `ancestors` (1 = direct).
    depth: int
    # Tie strength, discounted per extra hop. Higher = closer. For ancestors:
    # the lineage edge weight (spawn/fork counts only).
    score: float


class NeighborsResponse(BaseModel):
    """GET /api/agents/{id}/neighbors response."""

    model_config = ConfigDict(frozen=True)

    # Undirected ties ranked by recency-weighted strength, strongest first.
    neighbors: list[NeighborRow]
    # The spawn/fork chain above the queried agent, nearest ancestor first.
    ancestors: list[NeighborRow]


class BornChainRow(BaseModel):
    """One ancestor in GET /api/agents/{id}/born-chain — the immutable birth
    chain above the queried agent, nearest ancestor first (1 = direct birth
    parent). Carries what the inherited-memory context note needs (`machine`
    decides which ancestors it can read locally); no tie score, because this
    route reads no tie graph."""

    model_config = ConfigDict(frozen=True)

    agent_id: int
    label: str | None
    status: str
    machine: str | None
    depth: int


class BornChainResponse(BaseModel):
    """GET /api/agents/{id}/born-chain response."""

    model_config = ConfigDict(frozen=True)

    # The spawn/fork chain above the queried agent, nearest ancestor first.
    ancestors: list[BornChainRow]
