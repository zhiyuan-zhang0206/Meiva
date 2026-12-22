# meiva:note
# The schedule decisions of `HostCapabilityService`: which agent a new schedule targets and how a
# stored schedule row reads in the SDK's `meiva.schedules.Schedule` shape. The service shell reads
# the stores and runs the effects; the read decisions (memory hits, birth chain) are `reads.py`.

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from base.api_contracts.host.host_capability_wire import CreateSchedule
from base.api_contracts.host.schedule_capability import (
    CapabilityScheduleRow,
    Schedule,
    ScheduleTriggerKind,
)


# meiva:note
# One schedule a capability caller asks for, whichever transport carried it. `target` is an agent
# number or UUID text as the caller named it, `None` for "the creator itself"; `run_at` is
# ISO-8601 text with an offset.
@dataclass(frozen=True, slots=True)
class ScheduleSpec:
    name: str
    trigger_kind: ScheduleTriggerKind
    message: str
    target: int | str | None = None
    run_at: str | None = None
    cron_expr: str | None = None
    interval_seconds: int | None = None
    timezone: str | None = None
    timeout_seconds: int = 600
    description: str | None = None
    enabled: bool = True


def schedule_spec(request: CreateSchedule) -> ScheduleSpec:
    return ScheduleSpec(
        name=request.name,
        trigger_kind=request.trigger_kind,
        message=request.message,
        target=request.target,
        run_at=None if request.run_at is None else request.run_at.isoformat(),
        cron_expr=request.cron_expr,
        interval_seconds=request.interval_seconds,
        timezone=request.timezone,
        timeout_seconds=request.timeout_seconds,
        description=request.description,
        enabled=request.enabled,
    )


# meiva:note
# The agent a schedule's message is delivered to: the one the caller named, else the creating
# agent itself. A caller with no agent identity (an external MCP client) must name one.
def schedule_target(spec: ScheduleSpec, creator: UUID | None) -> int | str:
    if spec.target is not None:
        return spec.target
    if creator is None:
        raise ValueError("target_agent is required")
    return str(creator)


def sdk_schedule_row(row: Mapping[str, object]) -> Schedule:
    """Project a host capability row into the SDK's typed schedule."""
    host = CapabilityScheduleRow.model_validate(row)
    fields = host.model_dump(
        exclude={
            "creator_alias",
            "creator_agent_uuid",
            "target_alias",
            "target_agent_uuid",
            "source",
            "read_only",
        },
    )
    return Schedule.model_validate_json(
        json.dumps(
            {
                **fields,
                "created_by_agent_uuid": host.creator_agent_uuid,
                "created_by_alias": host.creator_alias,
                "target_agent_id": host.target_alias,
            }
        )
    )
