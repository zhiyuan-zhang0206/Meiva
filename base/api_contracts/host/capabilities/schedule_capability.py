"""Wire contracts of the host schedule capability shared by SDK/MCP projections."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.host.capabilities.agent.caller_identity import CallerAgent
from base.api_contracts.runtime.events import MAX_SEQ, AgentAlias

type ScheduleTriggerKind = Literal["at", "cron", "every"]
type ScheduleOperation = Literal["cancel", "enable", "disable", "run_now"]
type ScheduleRunAction = Literal["continue", "stop", "cancel"]
type ScheduleId = Annotated[int, Field(gt=0, le=MAX_SEQ)]
# How long one script run may take. The one bound for every way to declare a schedule.
type ScheduleTimeout = Annotated[int, Field(ge=1, le=86_400)]
# A listing answers with every script an Agent has, within one reply (`HOST_SDK_READ_LIMIT`).
type ScheduleScript = Annotated[str, Field(min_length=1, max_length=64 * 1024, pattern=r"\S")]


class ScheduleRunResult(BaseModel):
    """Structured outcome returned by a schedule script's top-level `run()` function."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    action: ScheduleRunAction = "continue"
    message: str | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _validate_message(self) -> Self:
        if self.message is not None and not self.message.strip():
            raise ValueError("message must be a non-empty string or None")
        return self

    @classmethod
    def noop(cls, note: str | None = None) -> ScheduleRunResult:
        """Stay silent (0 tokens) and keep the schedule running."""
        return cls(action="continue", message=None, note=note)

    @classmethod
    def wake(
        cls,
        message: str,
        *,
        stop: bool = False,
        cancel: bool = False,
        note: str | None = None,
    ) -> ScheduleRunResult:
        """Deliver `message` idempotently and optionally stop or cancel the schedule."""
        if stop and cancel:
            raise ValueError("stop and cancel are mutually exclusive")
        if not message.strip():
            raise ValueError("message must be a non-empty string")
        action: ScheduleRunAction = "cancel" if cancel else "stop" if stop else "continue"
        return cls(action=action, message=message, note=note)

    @classmethod
    def stop(cls, note: str | None = None) -> ScheduleRunResult:
        """Disable the schedule without waking any agent."""
        return cls(action="stop", message=None, note=note)

    @classmethod
    def cancel(cls, note: str | None = None) -> ScheduleRunResult:
        """Delete the schedule without waking any agent."""
        return cls(action="cancel", message=None, note=note)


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


def _validate_trigger_fields(
    *,
    trigger_kind: ScheduleTriggerKind,
    run_at: str | None,
    cron_expr: str | None,
    interval_seconds: int | None,
) -> None:
    if trigger_kind == "at":
        if not run_at:
            raise ValueError("trigger_kind='at' requires run_at")
        parsed = datetime.fromisoformat(run_at)
        if parsed.utcoffset() is None:
            raise ValueError("run_at must be timezone-aware ISO-8601")
    elif run_at is not None:
        raise ValueError("run_at is only supported for trigger_kind='at'")
    elif trigger_kind == "cron":
        if not cron_expr or not cron_expr.strip():
            raise ValueError("trigger_kind='cron' requires cron_expr")
    elif interval_seconds is None or interval_seconds < 30:
        raise ValueError("trigger_kind='every' requires interval_seconds >= 30")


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
    timeout_seconds: ScheduleTimeout = 600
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
        _validate_trigger_fields(
            trigger_kind=self.trigger_kind,
            run_at=self.run_at,
            cron_expr=self.cron_expr,
            interval_seconds=self.interval_seconds,
        )
        return self


class CreateLocalScheduleQuery(BaseModel):
    """`/mcp/local` `create_schedule`: accepts either `message` or Python `script`."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    name: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
    trigger_kind: ScheduleTriggerKind
    message: Annotated[str, Field(min_length=1, pattern=r"\S")] | None = None
    script: ScheduleScript | None = None
    target_agent: ScheduleTarget | None = None
    run_at: str | None = None
    cron_expr: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    interval_seconds: Annotated[int, Field(ge=30)] | None = None
    timezone: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    timeout_seconds: ScheduleTimeout = 600
    description: Annotated[str, Field(max_length=4096)] | None = None
    enabled: bool = True
    caller: CallerAgent = Field(default_factory=str)

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if "caller" in self.model_fields_set and not self.caller.strip():
            raise ValueError("caller must be a non-empty agent UUID when supplied")
        if (self.script is None) == (self.message is None):
            raise ValueError("exactly one of script or message is required")
        if self.message is not None and self.target_agent is None:
            raise ValueError("message schedules require target_agent")
        _validate_trigger_fields(
            trigger_kind=self.trigger_kind,
            run_at=self.run_at,
            cron_expr=self.cron_expr,
            interval_seconds=self.interval_seconds,
        )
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
