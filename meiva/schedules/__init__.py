"""Machine schedules that deliver a message to an agent on a trigger."""

from __future__ import annotations

import builtins
from datetime import datetime
from uuid import UUID

from base.api_contracts.host.host_capability_wire import CreateSchedule
from base.api_contracts.host.schedule_capability import (
    Schedule,
    ScheduleOperation,
    ScheduleTriggerKind,
)
from meiva.sdk_surface import attachment_transport
from meiva.sdk_surface.validation import peer_target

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


def _create(
    *,
    name: str,
    trigger_kind: ScheduleTriggerKind,
    message: str,
    target_agent_id: int | UUID | str | None,
    run_at: datetime | None,
    cron_expr: str | None,
    interval_seconds: int | None,
    timezone: str | None,
    timeout_seconds: int,
    description: str | None,
    enabled: bool,
) -> Schedule:
    request = CreateSchedule(
        name=name,
        trigger_kind=trigger_kind,
        message=message,
        target=None if target_agent_id is None else peer_target(target_agent_id, "target_agent_id"),
        run_at=run_at,
        cron_expr=cron_expr,
        interval_seconds=interval_seconds,
        timezone=timezone,
        timeout_seconds=timeout_seconds,
        description=description,
        enabled=enabled,
    )
    host = attachment_transport.require_host_client(_SDK)
    return host.create_schedule(request)


def at(
    run_at: datetime,
    *,
    name: str,
    message: str,
    target_agent_id: int | UUID | str | None = None,
    timezone: str | None = None,
    timeout_seconds: int = 600,
    description: str | None = None,
    enabled: bool = True,
) -> Schedule:
    """Create a one-shot schedule; a missed instant fires once after machine recovery.

    At `run_at` the machine delivers `message` to `target_agent_id`, an Agent's UUID or
    alias, which defaults to you. You own the schedule.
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
    )


def cron(
    expression: str,
    *,
    name: str,
    message: str,
    target_agent_id: int | UUID | str | None = None,
    timezone: str | None = None,
    timeout_seconds: int = 600,
    description: str | None = None,
    enabled: bool = True,
) -> Schedule:
    """Create a cron schedule whose fires never overlap or replay old missed slots.

    Each fire delivers `message` to `target_agent_id`, an Agent's UUID or alias, which
    defaults to you. `expression` is read in `timezone`, an IANA name that defaults to your machine's
    system timezone. You own the schedule.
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
    )


def every(
    interval_seconds: int,
    *,
    name: str,
    message: str,
    target_agent_id: int | UUID | str | None = None,
    timezone: str | None = None,
    timeout_seconds: int = 600,
    description: str | None = None,
    enabled: bool = True,
) -> Schedule:
    """Create a fixed-interval schedule, with at least 30 seconds between fires.

    Each fire delivers `message` to `target_agent_id`, an Agent's UUID or alias, which
    defaults to you. You own the schedule.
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
    )


def list() -> builtins.list[Schedule]:
    """List the calling agent's own schedules, including stopped (disabled) ones.

    A cancelled schedule is removed and is not listed.
    """
    host = attachment_transport.require_host_client(_SDK)
    return builtins.list(host.read_schedules())


def get(schedule_id: int) -> Schedule:
    """Get one schedule by id."""
    host = attachment_transport.require_host_client(_SDK)
    return host.read_schedule(schedule_id)


def _action(schedule_id: int, operation: ScheduleOperation) -> Schedule:
    host = attachment_transport.require_host_client(_SDK)
    return host.manage_schedule(schedule_id, operation)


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
