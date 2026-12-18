from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from base.api_contracts.agent_contract import Harness
from base.api_contracts.web.statistics import AgentCost, StatsWindowHours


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
    host_agent_id: int | None = None
    created_by_agent_id: int | None = None
    machine: str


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


class BackgroundTaskUnavailable(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["unavailable"] = "unavailable"
    reason: Literal["expired", "offline"]


class ShellTaskDetail(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["shell"] = "shell"
    task: BackgroundTask
    shell_session_id: NonNegativeInt


class AgentInspectStatistics(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": (
                "Window-dependent usage of one agent, read from the usage ledger.\n"
                "\n"
                "``window_hours`` identifies the requested view; ``applied_window_hours`` echoes the served\n"
                "hour window."
            )
        },
    )

    agent_id: int
    window_hours: StatsWindowHours | None = None
    applied_window_hours: int | None = None
    cost: AgentCost
