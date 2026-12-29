"""Schedules that run a script or deliver a message to an agent on a trigger."""

from __future__ import annotations

import builtins
from datetime import datetime
from uuid import UUID

from base.api_contracts.host.capabilities.host_capability_wire import CreateSchedule
from base.api_contracts.host.capabilities.schedule_capability import (
    Schedule,
    ScheduleOperation,
    ScheduleTriggerKind,
)
from base.api_contracts.host.capabilities.schedule_capability import (
    ScheduleRunResult as ScheduleRunResult,
)
from meiva.sdk_surface.context.validation import peer_target
from meiva.sdk_surface.operations.attachments import attachment_transport

__all_for_meiva__ = [
    "Schedule",
    "ScheduleRunResult",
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
    script: str | None,
    message: str | None,
    target_agent_id: int | UUID | str | None,
    run_at: datetime | None,
    cron_expr: str | None,
    interval_seconds: int | None,
    timezone: str | None,
    timeout_seconds: int,
    description: str | None,
    enabled: bool,
) -> Schedule:
    if (script is None) == (message is None):
        raise ValueError("exactly one of script or message is required")
    request = CreateSchedule(
        name=name,
        trigger_kind=trigger_kind,
        script=script,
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
    script: str | None = None,
    message: str | None = None,
    target_agent_id: int | UUID | str | None = None,
    timezone: str | None = None,
    timeout_seconds: int = 600,
    description: str | None = None,
    enabled: bool = True,
) -> Schedule:
    """Create a one-shot schedule; a missed instant fires once after machine recovery.

    Pass exactly one of `script` and `message`. At `run_at` the machine runs `script`, or
    delivers `message` to `target_agent_id`, an Agent's UUID or alias, which defaults to you.
    `script` is as in `every`. You own the schedule.
    """
    if run_at.utcoffset() is None:
        raise ValueError("run_at must be timezone-aware")
    return _create(
        name=name,
        trigger_kind="at",
        script=script,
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
    script: str | None = None,
    message: str | None = None,
    target_agent_id: int | UUID | str | None = None,
    timezone: str | None = None,
    timeout_seconds: int = 600,
    description: str | None = None,
    enabled: bool = True,
) -> Schedule:
    """Create a cron schedule whose fires never overlap or replay old missed slots.

    Pass exactly one of `script` and `message`. Each fire runs `script`, or delivers `message`
    to `target_agent_id`, an Agent's UUID or alias, which defaults to you. `script` is as in
    `every`. `expression` is read in `timezone`, an IANA name that defaults to your machine's
    system timezone. You own the schedule.
    """
    return _create(
        name=name,
        trigger_kind="cron",
        script=script,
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
    script: str | None = None,
    message: str | None = None,
    target_agent_id: int | UUID | str | None = None,
    timezone: str | None = None,
    timeout_seconds: int = 600,
    description: str | None = None,
    enabled: bool = True,
) -> Schedule:
    """Create a fixed-interval schedule, with at least 30 seconds between fires.

    Pass exactly one of `script` and `message`. Each fire delivers `message` to
    `target_agent_id`, an Agent's UUID or alias, which defaults to you, or runs `script`: plain
    Python that starts no turn and costs no tokens unless it wakes an agent. A script whose last
    top-level `def run` accepts zero arguments (e.g. `def run() -> ScheduleRunResult`) returns
    `ScheduleRunResult.noop(...)`, `.wake(message, stop=..., cancel=...)`, `.stop(...)`, or
    `.cancel(...)`; `.wake(...)` targets `target_agent_id` when set, otherwise you. A script
    without a zero-arg top-level `def run` (including helpers with required parameters such as
    `def run(a, b)`) executes as `__main__` and may call `meiva.agents.send_message(agent_id, text)`. It runs as you, in `schedules/<id>/`
    of your workspace, where its files stay between fires, `latest.log` has its last output and
    `timeout_seconds` ends it. When it starts to fail you get one message, and after 5 consecutive
    failures the schedule is disabled automatically with one notice. You own the schedule.
    """
    if interval_seconds < 30:
        raise ValueError("interval_seconds must be at least 30")
    return _create(
        name=name,
        trigger_kind="every",
        script=script,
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
    """Run the script or deliver the message now, without changing the next fire."""
    return _action(schedule_id, "run_now")
