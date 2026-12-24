"""The schedule engine's loop as a side service of the Host."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from uuid import UUID

from base.daemon.side_services import SideServices
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    run_schedule_engine,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import RunState, ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import NewSchedule
from meiva_meta_harness.agent_host.invocation.host_schedules.tests.engine_rig import (
    OWNER,
    T0,
    Rig,
    make_rig,
)

_TARGET = UUID("0190a000-0000-7000-8000-00000000f002")


@asynccontextmanager
async def _looping(rig: Rig) -> AsyncGenerator[SideServices]:
    stop = asyncio.Event()
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        side = SideServices(tasks, stop, 0.01, longest_retry_s=0.05)
        serve = partial(run_schedule_engine, rig.engine, stop)
        _ = side.start("schedules", serve, close=rig.engine.stop)
        yield side
        stop.set()


async def _reason(side: SideServices, state: str) -> str:
    while (found := side.health()[0]).state != state:
        await asyncio.sleep(0.01)
    return found.reason or ""


def _new(*, script: str | None = None, message: str | None = None) -> NewSchedule:
    return NewSchedule(
        name="poll",
        description=None,
        trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=3600),
        action="message" if script is None else "script",
        timeout_seconds=60,
        next_fire_at=T0,
        created_by=f"agent:{OWNER}",
        target_agent_uuid=None if message is None else str(_TARGET),
        message=message,
        script_text=script,
    )


def _rename_schedules(rig: Rig, name: str, to: str) -> None:
    with rig.databases.host_transaction(write=True) as conn:
        _ = conn.execute(f"ALTER TABLE {name} RENAME TO {to}")


async def test_a_running_script_outlives_a_failing_loop_and_ends_with_the_host(
    tmp_path: Path,
) -> None:
    rig = await asyncio.to_thread(make_rig, tmp_path)
    script = _new(script="import time; time.sleep(60)")
    row = await asyncio.to_thread(rig.engine.create, OWNER, script)
    _ = await asyncio.to_thread(rig.engine.run_now, OWNER, row.id)
    _rename_schedules(rig, "schedules", "schedules_away")

    async with _looping(rig) as side:
        assert "no such table: schedules" in await _reason(side, "degraded")
        _rename_schedules(rig, "schedules_away", "schedules")
        _ = await _reason(side, "up")
        [run] = rig.engine.runs(OWNER, row.id, limit=9)
        assert run.state is RunState.RUNNING

    [run] = rig.engine.runs(OWNER, row.id, limit=9)
    assert (run.state, run.error) == (RunState.INTERRUPTED, "host stopped")


async def test_schedules_that_are_held_back_are_reported_while_the_others_fire(
    tmp_path: Path,
) -> None:
    rig = await asyncio.to_thread(make_rig, tmp_path)
    _ = await asyncio.to_thread(rig.engine.create, None, _new(message="tick"))
    rig.databases.frozen.add(OWNER)

    async with _looping(rig) as side:
        reason = await _reason(side, "degraded")
        assert str(OWNER) in reason and "frozen for transfer" in reason
        while not rig.sink.sent:
            await asyncio.sleep(0.01)
        rig.databases.frozen.clear()
        await asyncio.to_thread(rig.engine.reload)
        _ = await _reason(side, "up")
    assert [content for *_, content in rig.sink.sent] == ["tick"]
