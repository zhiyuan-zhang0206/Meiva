# meiva:note
# The schedule decisions of `HostCapabilityService`: which agent a new schedule targets and how a
# stored schedule row reads in the SDK's `meiva.schedules.Schedule` shape. The service shell reads
# the stores and runs the effects; the read decisions (memory hits, birth chain) are `reads.py`.

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from base.agents.incarnation.host_capability_wire import (
    CreateSchedule,
    ScheduleReadFields,
)


# meiva:note
# One schedule a capability caller asks for, whichever transport carried it. `target` is an agent
# number or UUID text as the caller named it, `None` for "the creator itself"; `run_at` is
# ISO-8601 text with an offset.
@dataclass(frozen=True, slots=True)
class ScheduleSpec:
    name: str
    trigger_kind: Literal["at", "cron", "every"]
    message: str
    target: int | str | None = None
    run_at: str | None = None
    cron_expr: str | None = None
    interval_seconds: int | None = None
    timezone: str | None = None
    timeout_seconds: int = 600
    description: str | None = None
    enabled: bool = True
    machine: str | None = None


def trigger_kind_of(value: str) -> Literal["at", "cron", "every"]:
    match value:
        case "at" | "cron" | "every":
            return value
        case _:
            raise ValueError(f"trigger_kind must be one of at, cron, every; got {value!r}")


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
        machine=request.machine,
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


# meiva:note
# A schedule runs on the host that created it. A caller that names another machine is refused
# rather than stored on this one.
def require_local_machine(spec: ScheduleSpec, local_node: str) -> None:
    requested = None if spec.machine is None else spec.machine.strip()
    if requested and requested != local_node:
        raise ValueError(f"a schedule runs on the host that creates it; this host is {local_node}")


# meiva:note
# A stored schedule row in the shape `meiva.schedules.Schedule` validates: the creator is the
# owner, the target keeps its number. The host's own keys stay so a caller can still see them;
# the delivery receipt of a `run_now` is not part of the row.
def sdk_schedule_row(row: Mapping[str, object]) -> ScheduleReadFields:
    fields: ScheduleReadFields = {}
    for key, value in row.items():
        if key == "delivery":
            continue
        if not (value is None or isinstance(value, (bool, int, str))):
            raise TypeError(f"schedule field {key!r} is not a scalar")
        fields[key] = value
    creator = fields.get("creator_alias")
    # domain-owner-ok: key mirrors the public meiva.schedules.Schedule field.
    fields["owner_agent_id"] = creator
    fields["created_by_agent_id"] = creator
    fields["target_agent_id"] = fields.get("target_alias")
    return fields
