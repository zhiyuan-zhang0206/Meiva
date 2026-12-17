"""Machine schedules that deliver a message to an agent on a trigger."""

from __future__ import annotations

import builtins
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from base.agents.incarnation.host_capability_wire import CreateSchedule, ScheduleOperation
from meiva.sdk_surface import attachment_transport

__all_for_meiva__ = [
    "Schedule",
    "at",
    "cancel",
    "cron",
    "disable",
    "enable",
    "every",
    "get",
    "list",
    "run_now",
]

_SDK = "meiva.schedules"


class Schedule(BaseModel):
    """The durable trigger, placement, lifecycle state, and payload of one schedule."""

    model_config = ConfigDict(frozen=True)

    id: int
    name: str
    description: str | None
    message: str | None = None
    enabled: bool
    status: str
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    machine: str
    owner_agent_id: int | None
    created_by_agent_id: int | None = None
    target_agent_id: int | None = None
    trigger_kind: Literal["at", "cron", "every"]
    run_at: datetime | None
    cron_expr: str | None
    interval_seconds: int | None
    timezone: str
    timeout_seconds: int
    next_launch_at: datetime | None


def _create(
    *,
    name: str,
    trigger_kind: Literal["at", "cron", "every"],
    message: str,
    target_agent_id: int | None,
    run_at: datetime | None,
    cron_expr: str | None,
    interval_seconds: int | None,
    timezone: str | None,
    timeout_seconds: int,
    description: str | None,
    enabled: bool,
    machine: str | None,
) -> Schedule:
    request = CreateSchedule(
        name=name,
        trigger_kind=trigger_kind,
        message=message,
        target=target_agent_id,
        run_at=run_at,
        cron_expr=cron_expr,
        interval_seconds=interval_seconds,
        timezone=timezone,
        timeout_seconds=timeout_seconds,
        description=description,
        enabled=enabled,
        machine=machine,
    )
    host = attachment_transport.require_node_host_client(_SDK)
    return Schedule.model_validate(host.create_schedule(request))


def at(
    run_at: datetime,
    *,
    name: str,
    message: str,
    target_agent_id: int | None = None,
    timezone: str | None = None,
    timeout_seconds: int = 600,
    description: str | None = None,
    enabled: bool = True,
    machine: str | None = None,
) -> Schedule:
    """Create a one-shot schedule; a missed instant fires once after machine recovery.

    At `run_at` the machine delivers `message` to `target_agent_id`, which defaults
    to you. You own the schedule.
    """
    if run_at.utcoffset() is None:
        raise ValueError("run_at must be timezone-aware")
    return _create(
        name=name,
        trigger_kind="at",
        message=message,
        target_agent_id=target_agent_id,
        run_at=run_at,
        cron_expr=None,
        interval_seconds=None,
        timezone=timezone,
        timeout_seconds=timeout_seconds,
        description=description,
        enabled=enabled,
        machine=machine,
    )


def cron(
    expression: str,
    *,
    name: str,
    message: str,
    target_agent_id: int | None = None,
    timezone: str | None = None,
    timeout_seconds: int = 600,
    description: str | None = None,
    enabled: bool = True,
    machine: str | None = None,
) -> Schedule:
    """Create a cron schedule whose fires never overlap or replay old missed slots.

    Each fire delivers `message` to `target_agent_id`, which defaults to you.
    `timezone` defaults to UTC. You own the schedule.
    """
    return _create(
        name=name,
        trigger_kind="cron",
        message=message,
        target_agent_id=target_agent_id,
        run_at=None,
        cron_expr=expression,
        interval_seconds=None,
        timezone=timezone,
        timeout_seconds=timeout_seconds,
        description=description,
        enabled=enabled,
        machine=machine,
    )


def every(
    interval_seconds: int,
    *,
    name: str,
    message: str,
    target_agent_id: int | None = None,
    timezone: str | None = None,
    timeout_seconds: int = 600,
    description: str | None = None,
    enabled: bool = True,
    machine: str | None = None,
) -> Schedule:
    """Create a fixed-interval schedule, with at least 30 seconds between fires.

    Each fire delivers `message` to `target_agent_id`, which defaults to you.
    You own the schedule.
    """
    if interval_seconds < 30:
        raise ValueError("interval_seconds must be at least 30")
    return _create(
        name=name,
        trigger_kind="every",
        message=message,
        target_agent_id=target_agent_id,
        run_at=None,
        cron_expr=None,
        interval_seconds=interval_seconds,
        timezone=timezone,
        timeout_seconds=timeout_seconds,
        description=description,
        enabled=enabled,
        machine=machine,
    )


def list() -> builtins.list[Schedule]:
    """List all schedules, including completed, cancelled, and disabled rows."""
    host = (
        attachment_transport.node_schedule_client()
        or attachment_transport.require_node_host_client(_SDK)
    )
    return [Schedule.model_validate(row) for row in host.read_schedules()]


def get(schedule_id: int) -> Schedule:
    """Get one schedule by id."""
    host = (
        attachment_transport.node_schedule_client()
        or attachment_transport.require_node_host_client(_SDK)
    )
    return Schedule.model_validate(host.read_schedule(schedule_id))


def _action(schedule_id: int, operation: ScheduleOperation) -> Schedule:
    host = attachment_transport.require_node_host_client(_SDK)
    return Schedule.model_validate(host.manage_schedule(schedule_id, operation))


def cancel(schedule_id: int) -> Schedule:
    """Cancel the schedule: it never fires again."""
    return _action(schedule_id, "cancel")


def enable(schedule_id: int) -> Schedule:
    """Enable a schedule and calculate its next eligible fire."""
    return _action(schedule_id, "enable")


def disable(schedule_id: int) -> Schedule:
    """Disable future fires until the schedule is enabled again."""
    return _action(schedule_id, "disable")


def run_now(schedule_id: int) -> Schedule:
    """Deliver the schedule's message now, without changing its next fire."""
    return _action(schedule_id, "run_now")
