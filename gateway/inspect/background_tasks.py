from base.agents.observation.roster import MeivaWorker
from gateway.inspect.schemas import BackgroundTask, InspectorBackgroundWork
from ops.rpc_schemas import ShellInfo


def shell_task(shell: ShellInfo) -> BackgroundTask:
    return BackgroundTask(
        task_id=f"shell:{shell.id}",
        kind="shell",
        status="running",
        label=shell.name,
        started_at=shell.created_at,
        uptime_seconds=shell.uptime_seconds,
        expires_at=shell.expires_at,
        inspectable=shell.id >= 0,
        shell_session_id=shell.id if shell.id >= 0 else None,
    )


def project_background_work(
    shells: tuple[list[ShellInfo], bool],
    workers: list[MeivaWorker],
) -> InspectorBackgroundWork:
    return InspectorBackgroundWork(
        tasks=[shell_task(shell) for shell in shells[0]],
        meiva_workers=workers,
        shells_available=shells[1],
    )
