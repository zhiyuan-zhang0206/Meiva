# meiva:note
# The stored form of a new schedule and the wire form a stored row is answered with. These
# touch the schedule engine's row types and trigger validation, so they live beside the pure
# decisions of `decisions.py`, not in it.

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_schedules import NewSchedule, ScheduleRow
from meiva_meta_harness.agent_host.invocation.host_schedules.contracts import creator_uuid_of
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import format_instant
from meiva_meta_harness.agent_host.invocation.host_schedules.triggers import (
    first_fire,
    validate_trigger,
)

from .decisions import ScheduleSpec


# meiva:note
# The row a new schedule is stored as: a script, or a message to `target`. The zone is stored as an IANA name: the caller's, else
# the host's system zone, and there is none to fall back on when the system zone has no IANA name.
# A disabled schedule has no next fire.
def new_schedule(
    spec: ScheduleSpec,
    *,
    target: UUID | None,
    created_by: str | None,
    now: datetime,
    default_timezone: str | None,
) -> NewSchedule:
    name = spec.name.strip()
    if not name:
        raise ValueError("Schedule name must be non-empty")
    if spec.message is not None and not spec.message.strip():
        raise ValueError("Schedule message must be a non-empty string")
    if spec.timeout_seconds < 1:
        raise ValueError("timeout_seconds must be >= 1")
    zone = (spec.timezone or "").strip() or default_timezone
    if zone is None:
        raise ValueError(
            "this host's system timezone has no IANA name; pass an IANA timezone explicitly"
        )
    trigger = ScheduleTrigger(
        kind=spec.trigger_kind,
        timezone=zone,
        run_at=None if spec.run_at is None else datetime.fromisoformat(spec.run_at),
        cron_expr=spec.cron_expr,
        interval_seconds=spec.interval_seconds,
    )
    validate_trigger(trigger)
    return NewSchedule(
        name=name,
        description=spec.description,
        trigger=trigger,
        action="message" if spec.script is None else "script",
        timeout_seconds=spec.timeout_seconds,
        next_fire_at=first_fire(trigger, now=now) if spec.enabled else None,
        created_by=created_by,
        target_agent_uuid=None if target is None else str(target),
        message=spec.message,
        script_text=spec.script,
    )


def _instant(value: datetime | None) -> str | None:
    return None if value is None else format_instant(value)


# meiva:note
# A stored schedule in the dict `/mcp` and the SDK answer with. `source` says whose schedule it
# is: `local_agent` for an agent's own, `machine` for the host's. `creator_alias` and
# `target_alias` are the aliases when the agent has one. Only an agent's own row carries `script`:
# the machine's rows are what `/mcp` lists.
def schedule_wire(
    row: ScheduleRow,
    *,
    owner: UUID | None,
    node: str,
    alias_for: Callable[[UUID], int | None],
    removed: bool = False,
) -> dict[str, object]:
    creator_uuid = creator_uuid_of(row)
    target = None if row.target_agent_uuid is None else UUID(row.target_agent_uuid)
    status = "cancelled" if removed else "scheduled" if row.enabled else "stopped"
    script = {} if owner is None else {"script": row.script_text}
    return {
        **script,
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "trigger_kind": row.trigger.kind,
        "target_agent_uuid": row.target_agent_uuid,
        "target_alias": None if target is None else alias_for(target),
        "creator_agent_uuid": creator_uuid,
        "creator_alias": None if creator_uuid is None else alias_for(UUID(creator_uuid)),
        "message": row.message,
        "run_at": _instant(row.trigger.run_at),
        "cron_expr": row.trigger.cron_expr,
        "interval_seconds": row.trigger.interval_seconds,
        "timezone": row.trigger.timezone,
        "timeout_seconds": row.timeout_seconds,
        "next_launch_at": _instant(row.next_fire_at),
        "enabled": row.enabled and not removed,
        "status": status,
        "last_error": row.last_error,
        "machine": node,
        "created_at": _instant(row.created_at),
        "updated_at": _instant(row.updated_at),
        "source": "machine" if owner is None else "local_agent",
        "read_only": False,
    }
