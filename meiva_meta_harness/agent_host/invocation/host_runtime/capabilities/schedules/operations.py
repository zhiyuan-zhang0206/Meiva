# meiva:note
# Schedule operations of `HostCapabilityService`: create, list, read, manage, and send from a
# running schedule process. Wire shaping stays in `schedule_rows.py` and pure target/spec rules
# stay in `decisions.py`.

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_schedules import HostScheduleEngine, ScheduleRow
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError

from ..callers import ScheduleProcessCaller
from .decisions import ScheduleSpec, schedule_target
from .schedule_rows import new_schedule, schedule_wire


def _wire(
    row: ScheduleRow,
    owner: UUID | None,
    *,
    node: str,
    alias_for: Callable[[UUID], int | None],
    removed: bool = False,
) -> dict[str, object]:
    return schedule_wire(
        row,
        owner=owner,
        node=node,
        alias_for=alias_for,
        removed=removed,
    )


async def create_schedule(
    engine: HostScheduleEngine,
    spec: ScheduleSpec,
    *,
    creator: UUID | None,
    external: str | None = None,
    allow_script: bool = False,
    node: str,
    default_timezone: str | None,
    clock: Callable[[], datetime],
    alias_for: Callable[[UUID], int | None],
    resolve_agent: Callable[[int | str | UUID], Awaitable[UUID]],
) -> dict[str, object]:
    if spec.script is not None and creator is None and not allow_script:
        raise ValueError("only an agent of this host or /mcp/local creates a script schedule")
    target = (
        await resolve_agent(schedule_target(spec, creator))
        if spec.script is None or spec.target is not None
        else None
    )

    def run() -> dict[str, object]:
        created_by = (
            f"agent:{creator}"
            if creator is not None
            else None
            if external is None
            else f"external:{external}"
        )
        new = new_schedule(
            spec,
            target=target,
            created_by=created_by,
            now=clock(),
            default_timezone=default_timezone,
        )
        return _wire(engine.create(creator, new), creator, node=node, alias_for=alias_for)

    return await asyncio.to_thread(run)


async def list_schedules(
    engine: HostScheduleEngine,
    caller: UUID | None,
    *,
    node: str,
    alias_for: Callable[[UUID], int | None],
) -> list[dict[str, object]]:
    def run() -> list[dict[str, object]]:
        rows, _ = engine.snapshot(caller)
        return [_wire(row, caller, node=node, alias_for=alias_for) for row in rows]

    return await asyncio.to_thread(run)


async def get_schedule(
    engine: HostScheduleEngine,
    schedule_id: int,
    caller: UUID | None,
    *,
    node: str,
    alias_for: Callable[[UUID], int | None],
) -> dict[str, object]:
    return await asyncio.to_thread(
        lambda: _wire(
            engine.read(caller, schedule_id),
            caller,
            node=node,
            alias_for=alias_for,
        )
    )


async def manage_schedule(
    engine: HostScheduleEngine,
    schedule_id: int,
    action: str,
    *,
    caller: UUID | None,
    node: str,
    alias_for: Callable[[UUID], int | None],
) -> dict[str, object]:
    def run() -> dict[str, object]:
        match action:
            case "enable" | "disable":
                row = engine.set_enabled(caller, schedule_id, enabled=action == "enable")
                return {
                    **_wire(row, caller, node=node, alias_for=alias_for),
                    "action": action,
                }
            case "cancel":
                row = engine.read(caller, schedule_id)
                engine.delete(caller, schedule_id)
                return {
                    **_wire(row, caller, node=node, alias_for=alias_for, removed=True),
                    "action": action,
                }
            case "run_now":
                return {
                    **_wire(
                        engine.run_now(caller, schedule_id),
                        caller,
                        node=node,
                        alias_for=alias_for,
                    ),
                    "action": action,
                }
            case _:
                raise ValueError(
                    f"schedule action must be enable, disable, cancel or run_now: {action!r}"
                )

    return await asyncio.to_thread(run)


async def send_from_schedule(
    engine: HostScheduleEngine,
    target: int | UUID,
    content: str,
    operation_key: str,
    caller: ScheduleProcessCaller,
    *,
    resolve_agent: Callable[[int | str | UUID], Awaitable[UUID]],
    send_schedule_message: Callable[[UUID, str, str], None] | None,
) -> None:
    resolved = await resolve_agent(target)

    def run() -> None:
        if caller.owner is not None:
            key = f"{caller.run_key}:{operation_key}"
            engine.sink.from_agent(caller.owner, resolved, key, content)
            return
        if send_schedule_message is None:
            raise NotCurrentHostError("This host cannot deliver schedule messages")
        send_schedule_message(resolved, f"schedule-sdk:{operation_key}", content)

    await asyncio.to_thread(run)
