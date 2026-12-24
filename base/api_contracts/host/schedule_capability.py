"""Wire contracts of the host schedule capability shared by SDK/MCP projections."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.host.caller_identity import CallerAgent
from base.api_contracts.runtime_event import MAX_SEQ, AgentAlias

type ScheduleTriggerKind = Literal["at", "cron", "every"]
type ScheduleOperation = Literal["cancel", "enable", "disable", "run_now"]
type ScheduleId = Annotated[int, Field(gt=0, le=MAX_SEQ)]


def _clean_target(value: AgentAlias | str) -> AgentAlias | str:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("target_agent must name an agent")
        return stripped
    return value


type ScheduleTarget = Annotated[AgentAlias | str, AfterValidator(_clean_target)]


class ListSchedulesQuery(BaseModel):
    """MCP `list_schedules` takes no arguments."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class GetScheduleQuery(BaseModel):
    """MCP `get_schedule` names one schedule of the host scope."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    schedule_id: ScheduleId


class ManageScheduleQuery(BaseModel):
    """MCP `manage_schedule` applies one lifecycle action to a host schedule."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    schedule_id: ScheduleId
    action: ScheduleOperation


class CreateScheduleQuery(BaseModel):
    """MCP `create_schedule`: a strict host schedule request with optional attribution."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    name: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
    trigger_kind: ScheduleTriggerKind
    message: Annotated[str, Field(min_length=1, pattern=r"\S")]
    target_agent: ScheduleTarget
    run_at: str | None = None
    cron_expr: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    interval_seconds: Annotated[int, Field(ge=30)] | None = None
    timezone: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    timeout_seconds: Annotated[int, Field(ge=1, le=86_400)] = 600
    description: Annotated[str, Field(max_length=4096)] | None = None
    enabled: bool = True
    # Optional in the schema but absent is distinct from null: presence lives in
    # `model_fields_set`, strict validation rejects an explicit null, and the factory
    # keeps the schema from advertising a null default.
    caller: CallerAgent = Field(default_factory=str)

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if "caller" in self.model_fields_set and not self.caller.strip():
            raise ValueError("caller must be a non-empty agent UUID when supplied")
        if self.trigger_kind == "at":
            if not self.run_at:
                raise ValueError("trigger_kind='at' requires run_at")
            parsed = datetime.fromisoformat(self.run_at)
            if parsed.utcoffset() is None:
                raise ValueError("run_at must be timezone-aware ISO-8601")
        elif self.run_at is not None:
            raise ValueError("run_at is only supported for trigger_kind='at'")
        elif self.trigger_kind == "cron":
            if not self.cron_expr or not self.cron_expr.strip():
                raise ValueError("trigger_kind='cron' requires cron_expr")
        elif self.interval_seconds is None or self.interval_seconds < 30:
            raise ValueError("trigger_kind='every' requires interval_seconds >= 30")
        return self


class CapabilityScheduleRow(BaseModel):
    """The stored schedule row projected to the capability transports."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: int
    name: str
    description: str | None
    trigger_kind: ScheduleTriggerKind
    target_agent_uuid: str | None
    target_alias: AgentAlias | None
    creator_agent_uuid: str | None
    creator_alias: AgentAlias | None
    message: str | None
    run_at: str | None
    cron_expr: str | None
    interval_seconds: int | None
    timezone: str
    timeout_seconds: int
    next_launch_at: str | None
    enabled: bool
    status: str
    last_error: str | None
    machine: str
    created_at: str | None
    updated_at: str | None
    source: Literal["machine", "local_agent"]
    read_only: bool


class AgentScheduleRow(CapabilityScheduleRow):
    """An agent's own schedule: only its owner, through the SDK, is shown the script."""

    script: str | None


class CapabilityScheduleActionRow(CapabilityScheduleRow):
    """A managed schedule row with the action that was applied."""

    action: ScheduleOperation


class ScheduleListResult(BaseModel):
    """MCP `list_schedules` answer: the node scope's schedules."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schedules: tuple[CapabilityScheduleRow, ...]


class Schedule(BaseModel):
    """The durable trigger, placement, lifecycle state, and payload of one schedule."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: int
    name: str
    description: str | None
    script: str | None
    message: str | None
    enabled: bool
    status: str
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    machine: str
    created_by_agent_uuid: str | None
    created_by_alias: AgentAlias | None
    target_agent_uuid: str | None
    target_alias: AgentAlias | None
    trigger_kind: ScheduleTriggerKind
    run_at: datetime | None
    cron_expr: str | None
    interval_seconds: int | None
    timezone: str
    timeout_seconds: int
    next_launch_at: datetime | None
