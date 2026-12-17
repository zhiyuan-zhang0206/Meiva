from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from base.api_contracts.status import MachineStatus
from base.api_contracts.web.alerts import FiringAlerts
from base.api_contracts.web.statistics import StatsTokens, StatsWindowHours


class ServiceItem(BaseModel):
    model_config = ConfigDict(
        frozen=True, json_schema_extra={"description": ("Online status of a single daemon.")}
    )

    name: str
    label: str
    online: bool | None
    pid: int | None
    detail: str | None


class ServicesStatus(BaseModel):
    model_config = ConfigDict(
        frozen=True, json_schema_extra={"description": ("GET /api/status services sub-section.")}
    )

    items: list[ServiceItem]


class ClusterPanel(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": (
                "GET /api/status cluster sub-section — multi-machine view.\n"
                "\n"
                "`current_*` is the perspective of the gateway that received this\n"
                "request; `machines` is every machine registered in DB + live probe\n"
                "results."
            )
        },
    )

    current_machine: str
    current_serve_gateway: bool
    current_serve_agent_runner: bool
    current_serve_observability_station: bool = False
    current_paused: bool
    machines: list[MachineStatus]


class SystemStatus(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": ("GET /api/status response — System Status panel data all in one go.")
        },
    )

    services: ServicesStatus
    cluster: ClusterPanel


class StatsAttention(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": (
                "The user's own attention over the dashboard window, from the console's focus "
                "history and the user's chat messages. A look is one span of looking at one "
                "agent; a switch is a look at another agent within 10 minutes of the look before it, "
                "across tabs; a glance is a look under 30 seconds; quiet time is looking inside "
                "the configured quiet hours."
            )
        },
    )

    switches: NonNegativeInt
    looks: NonNegativeInt
    glances: NonNegativeInt
    looks_without_message: NonNegativeInt
    focused_seconds: float = Field(ge=0)
    mean_look_seconds: float | None = Field(ge=0, description="Null before the first look.")
    quiet_seconds: float | None = Field(ge=0, description="Null when no time zone is configured.")
    messages: NonNegativeInt


class StatsDashboard(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": (
                "GET /api/stats/dashboard response — the sidebar Status popover's data pulled in one shot.\n\n"
                "Point-in-time fields (`working_count`, `alerts`) report live cluster state.\n"
                "Windowed fields (`tokens`, cost slices, `attention`) aggregate over `applied_window_hours`.\n\n"
                "- `alerts`: alerts Grafana reports firing now (excluding the synthetic watchdog heartbeat "
                "and silenced or inhibited instances), the same answer as `/api/alerts/firing`; "
                "`state` says whether the counts are known."
            )
        },
    )

    working_count: NonNegativeInt
    window_hours: StatsWindowHours
    applied_window_hours: int | None = None
    tokens: StatsTokens
    cost_usd: float = Field(ge=0)
    subscription_cost_usd: float = Field(ge=0)
    usage_unpriced_calls: NonNegativeInt = 0
    usage_incomplete_reports: NonNegativeInt = 0
    openai_cost_usd: float | None = Field(default=None, ge=0)
    anthropic_cost_usd: float | None = Field(default=None, ge=0)
    google_cost_usd: float | None = Field(default=None, ge=0)
    alerts: FiringAlerts
    attention: StatsAttention
    as_of: datetime | None = None
