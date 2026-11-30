import asyncio
from typing import Protocol

from base.agents.observation.activity import MeivaWorker
from gateway.inspect.schemas import (
    BackgroundTask,
    BackgroundTaskUnavailable,
    InspectorBackgroundWork,
    SubagentOutputPage,
    SubagentTaskSnapshot,
)
from ops.rpc_schemas import ShellInfo


# meiva:link gateway/inspect/docs/inspect.md
class SubagentInspection(Protocol):
    async def list_tasks(self, agent_id: int, machine: str) -> SubagentTaskSnapshot: ...

    async def read_task(
        self, agent_id: int, machine: str, task_id: str, cursor: str | None
    ) -> SubagentOutputPage | BackgroundTaskUnavailable: ...


def shell_task(shell: ShellInfo) -> BackgroundTask:
    return BackgroundTask(
        task_id=f"shell:{shell.id}",
        kind="shell",
        status="running",
        label=shell.name,
        started_at=shell.created_at,
        uptime_seconds=shell.uptime_seconds,
        keeps_session_alive=False,
        inspectable=shell.id >= 0,
        shell_session_id=shell.id if shell.id >= 0 else None,
    )


def project_background_work(
    shells: tuple[list[ShellInfo], bool],
    subagents: SubagentTaskSnapshot,
    workers: list[MeivaWorker],
) -> InspectorBackgroundWork:
    return InspectorBackgroundWork(
        tasks=[*(shell_task(shell) for shell in shells[0]), *subagents.tasks],
        meiva_workers=workers,
        shells_available=shells[1],
        subagents_state=subagents.state,
    )


async def list_subagents(
    owner: SubagentInspection | None, agent_id: int, machine: str, *, timeout_s: float
) -> SubagentTaskSnapshot:
    if owner is None:
        return SubagentTaskSnapshot(tasks=[], state="unsupported")
    try:
        return await asyncio.wait_for(owner.list_tasks(agent_id, machine), timeout=timeout_s)
    except TimeoutError:
        return SubagentTaskSnapshot(tasks=[], state="offline")
