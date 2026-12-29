from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.runtime.events import UnavailableHosts

type TriggerKind = Literal["at", "cron", "every"]

type HostScheduleScope = Literal["machine", "local_agent"]


# meiva:note
# The schedule key a listing prints and every verb takes back: `host:scope:scope_agent:id`. This
# contract owns its format and its parse, so a client passes the key through without knowing it.
def schedule_key(
    host: str, scope: HostScheduleScope, schedule_id: int, scope_agent: str | None = None
) -> str:
    return f"{host}:{scope}:{scope_agent or ''}:{schedule_id}"


class ScheduleRunView(BaseModel):
    id: int
    ran_at: datetime
    ok: bool | None
    note: str | None
    scheduled_for: datetime | None = None


class ScheduleLogsView(BaseModel):
    source: str
    lines: list[str]


class ScheduleDeleteReply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    status: Literal["deleted"]


class HostScheduleEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schedule_key: str
    host: str
    scope: HostScheduleScope
    scope_agent: str | None = None
    id: int
    name: str
    description: str | None = None
    action: Literal["message", "script"]
    enabled: bool
    status: str
    last_error: str | None = None
    created_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    scope_alias: int | None = None
    created_by_agent_uuid: str | None = None
    created_by_alias: int | None = None
    trigger_kind: TriggerKind
    run_at: AwareDatetime | None = None
    cron_expr: str | None = None
    interval_seconds: int | None = None
    timezone: str
    timeout_seconds: int
    next_launch_at: AwareDatetime | None = None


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
    unavailable_hosts: UnavailableHosts
    unavailable_scopes: tuple[HostScheduleScopeIssue, ...] = ()


class HostScheduleTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    host: Annotated[str, Field(min_length=1, max_length=128)]
    scope: HostScheduleScope
    id: Annotated[int, Field(gt=0, le=2**63 - 1)]
    # FastAPI passes decoded JSON, so the UUID arrives as a string.
    scope_agent: Annotated[UUID7 | None, Field(strict=False)] = None

    @model_validator(mode="after")
    def _validate_scope(self) -> Self:
        if self.host.strip() != self.host:
            raise ValueError("host must not contain outer whitespace")
        if self.scope == "local_agent" and self.scope_agent is None:
            raise ValueError("local_agent schedules require scope_agent")
        if self.scope != "local_agent" and self.scope_agent is not None:
            raise ValueError("only local_agent schedules accept scope_agent")
        return self

    @classmethod
    def from_key(cls, key: str) -> Self:
        """The schedule a `schedule_key` names; the host is split off last, never cut."""
        parts = key.rsplit(":", 3)
        if len(parts) != 4 or not parts[3].isdecimal():
            raise ValueError(f"schedule key {key!r} is not host:scope:scope_agent:id")
        host, scope, agent, schedule_id = parts
        if scope not in {"machine", "local_agent"}:
            raise ValueError(f"schedule key {key!r} names an unknown scope {scope!r}")
        return cls.model_validate(
            {"host": host, "scope": scope, "id": int(schedule_id), "scope_agent": agent or None}
        )

    @property
    def key(self) -> str:
        agent = None if self.scope_agent is None else str(self.scope_agent)
        return schedule_key(self.host, self.scope, self.id, agent)


class HostScheduleRunsQuery(HostScheduleTarget):
    limit: Annotated[int, Field(ge=1, le=200)] = 50


class HostScheduleLogsQuery(HostScheduleTarget):
    lines: Annotated[int, Field(ge=1, le=2000)] = 200
