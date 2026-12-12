import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from base.agents.inbox.owner_write import AgentFrozenError, NotCurrentOwnerError
from base.native_process.process_control import ProcessControl
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.wake.schedule_manager.owner_local import (
    OwnerScheduleConfigurationError,
    OwnerScheduleRunner,
)

from .config import NodeConfig

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScheduleLaunch:
    interpreter: Path
    environment: Mapping[str, str]
    process_control: ProcessControl


def start_schedule_tasks(
    tasks: asyncio.TaskGroup,
    writes: OwnerLocalWrites,
    config: NodeConfig,
    launch: ScheduleLaunch,
    now: Callable[[], datetime],
    workspaces: Mapping[UUID, Path],
    stop: asyncio.Event,
) -> None:
    enabled = {
        entry.agent: entry.schedule_script_digests
        for entry in config.agents
        if entry.enable_schedules and entry.agent in workspaces
    }
    if not enabled:
        return

    def permit(agent: UUID, schedule_id: int, digest: str) -> bool:
        return enabled[agent].get(str(schedule_id)) == digest

    runner = OwnerScheduleRunner(
        host=writes,
        interpreter=launch.interpreter,
        launch_env=launch.environment,
        process_control=launch.process_control,
        now=now,
        permit_script=permit,
    )
    for agent in enabled:
        _ = tasks.create_task(_run_schedules(runner, agent, workspaces[agent], stop, config.poll_s))


async def _run_schedules(
    runner: OwnerScheduleRunner,
    agent: UUID,
    workspace: Path,
    stop: asyncio.Event,
    poll_s: float,
) -> None:
    last_error: str | None = None
    while not stop.is_set():
        try:
            _ = await asyncio.to_thread(runner.run_due, agent, workspace)
            last_error = None
        except (AgentFrozenError, NotCurrentOwnerError, OwnerScheduleConfigurationError) as exc:
            issue = str(exc)
            if issue != last_error:
                _log.warning("Owner-local schedules paused for %s: %s", agent, issue)
                last_error = issue
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)
