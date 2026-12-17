from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .placement import PlacementStatus

DEFAULT_COMMAND = "python schedule.py"

type TriggerKind = Literal["at", "cron", "every"]

type DeclarativeTriggerKind = Literal["at", "cron", "every"]

type HostScheduleScope = Literal["machine", "local_agent", "external"]


class ScheduleSummary(BaseModel):
    id: int
    name: str
    description: str | None
    command: str
    enabled: bool
    status: str
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    machine: str
    host_plugin: str | None = None
    host_agent_id: int | None = None
    created_by_agent_id: int | None = None
    managed: bool = False
    trigger_kind: TriggerKind
    run_at: datetime | None = None
    cron_expr: str | None = None
    interval_seconds: int | None = None
    timezone: str
    timeout_seconds: int
    next_launch_at: datetime | None = None
    placement_status: PlacementStatus
    placement_reason: str | None = None


class ScheduleView(ScheduleSummary):
    script: str


class ScheduleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    trigger_kind: DeclarativeTriggerKind
    script: str | None = None
    message: str | None = None
    target_agent_id: int | None = None
    run_at: datetime | None = None
    cron_expr: str | None = None
    interval_seconds: int | None = Field(default=None, ge=30)
    timezone: str | None = None
    timeout_seconds: int = Field(default=600, gt=0)
    command: str = DEFAULT_COMMAND
    description: str | None = None
    enabled: bool = True
    machine: str | None = None
    host_agent_id: int | None = None
    created_by_agent_id: int | None = None

    @model_validator(mode="after")
    def _validate_trigger(self) -> Self:
        _validate_payload(self)
        _validate_trigger_shape(self)
        return self


def _validate_payload(body: ScheduleCreate) -> None:
    if (body.script is None) == (body.message is None):
        raise ValueError("exactly one of script or message is required")
    if body.message is not None and body.target_agent_id is None and body.host_agent_id is None:
        raise ValueError("message requires target_agent_id or host_agent_id")


def _validate_trigger_shape(body: ScheduleCreate) -> None:
    if body.trigger_kind == "at":
        if body.run_at is None or body.run_at.utcoffset() is None:
            raise ValueError("at requires a timezone-aware run_at")
        if body.cron_expr is not None or body.interval_seconds is not None:
            raise ValueError("at accepts run_at only")
    elif body.trigger_kind == "cron":
        if not body.cron_expr or body.run_at is not None or body.interval_seconds is not None:
            raise ValueError("cron requires cron_expr only")
    elif body.interval_seconds is None or body.run_at is not None or body.cron_expr is not None:
        raise ValueError("every requires interval_seconds only")


class ScheduleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    script: str | None = None
    command: str | None = None
    description: str | None = None
    enabled: bool | None = None
    machine: str | None = None
    host_agent_id: int | None = None
    timeout_seconds: int | None = Field(default=None, gt=0)


class ScheduleRunView(BaseModel):
    id: int
    ran_at: datetime
    ok: bool | None
    agent_id: int | None
    note: str | None
    scheduled_for: datetime | None = None


class ScheduleLogsView(BaseModel):
    source: str
    lines: list[str]


class HostScheduleEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schedule_key: str
    host: str
    scope: HostScheduleScope
    scope_agent: str | None = None
    id: int
    name: str
    description: str | None = None
    command: str = DEFAULT_COMMAND
    enabled: bool
    status: str
    last_error: str | None = None
    created_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    machine: str
    agent_id: int | None = None
    created_by_agent_id: int | None = None
    plugin_name: str | None = None
    managed: bool
    trigger_kind: TriggerKind
    run_at: AwareDatetime | None = None
    cron_expr: str | None = None
    interval_seconds: int | None = None
    timezone: str
    timeout_seconds: int
    next_launch_at: AwareDatetime | None = None
    placement_status: PlacementStatus = "ok"
    placement_reason: str | None = None


# A scope of a host whose schedules are not listed, with the reason: an `agent.db` the first
# start could not import, or one the host cannot read now. Each is visible here rather than
# silently missing from the list.
class HostScheduleScopeIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    host: str
    scope: HostScheduleScope
    scope_agent: str | None = None
    agent_id: int | None = None
    reason: Annotated[str, Field(min_length=1)]


class HostSchedulesSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    observed_at: AwareDatetime
    schedules: tuple[HostScheduleEntry, ...]
    unavailable_nodes: tuple[str, ...] = ()
    unavailable_scopes: tuple[HostScheduleScopeIssue, ...] = ()


class HostScheduleTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    host: Annotated[str, Field(min_length=1, max_length=128)]
    scope: HostScheduleScope
    id: Annotated[int, Field(gt=0, le=2**63 - 1)]
    scope_agent: UUID7 | None = None

    @model_validator(mode="after")
    def _validate_scope(self) -> Self:
        if self.host.strip() != self.host:
            raise ValueError("host must not contain outer whitespace")
        if self.scope == "local_agent" and self.scope_agent is None:
            raise ValueError("local_agent schedules require scope_agent")
        if self.scope != "local_agent" and self.scope_agent is not None:
            raise ValueError("only local_agent schedules accept scope_agent")
        return self
