"""Project one Connect observation into the work that keeps a Cascade resident."""

import asyncio
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

import httpx

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.rpc import (
    AntigravityServer,
    extract_subagents_from_summaries,
    read_trajectory_steps,
)
from base.lm.harness.antigravity.trajectory import (
    RunStatus,
    TrajectoryStep,
    descendant_cascade_ids,
    live_step_status,
)
from base.lm.harness.antigravity.trajectory_fields import summary_activity, timestamp
from base.native_process.background_work import BackgroundItem, BackgroundKind, describe

# A live task can be older than the transcript tail. Bound each full step read
# independently of the foreground and keep partial observations safe.
TASK_SNAPSHOT_MAX_BYTES = 32 * 1024 * 1024
_MAX_CONCURRENT_STEP_READS = 8


def unknown_background_item(parent: str | None = None) -> BackgroundItem:
    return BackgroundItem(
        BackgroundKind.TURN,
        "Antigravity background work unverified",
        item_id=f"unverified:{parent}" if parent else "unverified",
        parent_id=parent,
    )


def _task_item(step: TrajectoryStep, parent: str | None) -> BackgroundItem | None:
    task = step.task
    if task is None or not live_step_status(step.status):
        return None
    schedule = step.schedule
    if schedule is not None:
        if schedule.outcome is not None:
            return None
        kind = BackgroundKind.CRON if schedule.mode == "cron" else BackgroundKind.SCHEDULE
    elif task.moved_to_background_at is not None:
        kind = BackgroundKind.COMMAND if step.command_line else BackgroundKind.TURN
    else:
        return None
    return BackgroundItem(
        kind,
        describe(task.title or task.description or step.command_line or task.id),
        item_id=task.id,
        started_at=task.moved_to_background_at,
        scheduled_at=schedule.fire_time if schedule is not None else None,
        parent_id=parent,
    )


def _local_work(
    summary: object,
    steps: Sequence[TrajectoryStep] | None,
    parent: str | None,
) -> tuple[BackgroundItem, ...]:
    if steps is None:
        return (unknown_background_item(parent),)
    work = tuple(item for step in steps if (item := _task_item(step, parent)) is not None)
    count = summary_activity(summary).background_task_count
    if count > len(work) and (
        not any(step.task is not None and not live_step_status(step.status) for step in steps)
        or any(live_step_status(step.status) and step.task is None for step in steps)
    ):
        # The summary can precede terminal steps (especially after cancel). Keep
        # activity unknown only when native steps cannot explain the active work.
        return (*work, unknown_background_item(parent))
    return work


def _descendant_work(
    summaries: Mapping[str, object],
    parent: str,
    work: Mapping[str, tuple[BackgroundItem, ...]],
    steps_by_id: Mapping[str, Sequence[TrajectoryStep] | None],
    *,
    app_data_dir: Path | None,
) -> Iterator[BackgroundItem]:
    subs = extract_subagents_from_summaries(
        summaries,
        parent,
        app_data_dir=app_data_dir,
        extra_working={
            cid
            for cid, steps in steps_by_id.items()
            if steps
            and any(live_step_status(step.status) and not step.backgrounded for step in steps)
        },
        extra_backgrounds={cid for cid, items in work.items() if items},
    )
    for sub in subs:
        yield BackgroundItem(
            BackgroundKind.AGENT,
            describe(sub.label or "sub-agent"),
            item_id=sub.external_id,
            parent_id=sub.parent_id,
            started_at=timestamp(sub.started_at),
            working=sub.working,
        )
        local = work.get(sub.external_id, ())
        yield from local
        if not local and not sub.working and sub.has_live_background:
            yield BackgroundItem(
                BackgroundKind.TURN,
                "waiting for dependent work",
                item_id=f"waiting:{sub.external_id}",
                parent_id=sub.external_id,
            )


def _project_work(
    summaries: Mapping[str, object],
    parent: str,
    steps_by_id: Mapping[str, Sequence[TrajectoryStep] | None],
    *,
    app_data_dir: Path | None,
) -> tuple[BackgroundItem, ...]:
    work = {
        cid: _local_work(summaries.get(cid), steps, None if cid == parent else cid)
        for cid, steps in steps_by_id.items()
    }
    items = [
        *work.get(parent, ()),
        *_descendant_work(summaries, parent, work, steps_by_id, app_data_dir=app_data_dir),
    ]
    summary = summaries.get(parent)
    activity = summary_activity(summary)
    if not items and (
        activity.has_running_subagents
        or (activity.not_fully_idle and not activity.background_task_count)
        or RunStatus.summary_is_waiting_for_dependents(summary)
    ):
        items.append(unknown_background_item())
    return tuple(items)


async def read_background_work(
    server: AntigravityServer,
    parent: str,
    summaries: Mapping[str, object],
    *,
    timeout: float,
    client: httpx.AsyncClient,
    app_data_dir: Path | None = None,
) -> tuple[BackgroundItem, ...]:
    if not is_object_dict(summaries.get(parent)):
        return (unknown_background_item(),)
    candidates = tuple(
        cid
        for cid in (parent, *descendant_cascade_ids(summaries, parent))
        if (activity := summary_activity(summaries.get(cid))).background_task_count
        or (
            activity.not_fully_idle
            and not activity.has_running_subagents
            and not RunStatus.summary_is_running(summaries.get(cid))
        )
    )
    limit = asyncio.Semaphore(_MAX_CONCURRENT_STEP_READS)

    async def read(cid: str) -> Sequence[TrajectoryStep] | None:
        async with limit:
            try:
                return await read_trajectory_steps(
                    server,
                    cid,
                    step_offset=0,
                    timeout=timeout,
                    client=client,
                    max_bytes=TASK_SNAPSHOT_MAX_BYTES,
                )
            except (OSError, RuntimeError, ValueError, httpx.HTTPError):
                return None

    steps = await asyncio.gather(*(read(cid) for cid in candidates))
    return await asyncio.to_thread(
        _project_work,
        summaries,
        parent,
        dict(zip(candidates, steps, strict=True)),
        app_data_dir=app_data_dir,
    )
