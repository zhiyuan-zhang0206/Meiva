from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime

from base.agents.observation.harness_background import (
    SCHEDULE_BACKGROUND_KINDS,
    AgentHarnessBackground,
)
from base.agents.observation.roster import MeivaWorker
from base.api_contracts.agent_contract import AgentStatus, Harness
from base.lm.harness.session import BackgroundItem, BackgroundKind
from gateway.inspect.schemas import BackgroundTask, InspectorBackgroundWork, InspectorScheduleInfo
from ops.rpc_schemas import ShellInfo

_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_MAX_TOKEN_LEN = 112
_SCHEDULE_STATUS_ORDER = {"running": 0, "error": 1, "scheduled": 2, "stopped": 3}
_KNOWN_HARNESS_VALUES = frozenset(harness.value for harness in Harness)


def _epoch_to_utc(epoch: float | None) -> datetime | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC)


def _resolve_harness(raw: str | None, fallback: Harness) -> Harness:
    if raw and raw in _KNOWN_HARNESS_VALUES:
        return Harness(raw)
    return fallback


def _unique_harness_token(item: BackgroundItem, *, prefix: str, index: int, used: set[str]) -> str:
    candidate = ""
    if item.item_id:
        candidate = _SAFE_TOKEN_RE.sub("-", item.item_id.strip()).strip("-")[:_MAX_TOKEN_LEN]
    if not candidate:
        digest = hashlib.sha256(
            f"{item.kind.value}:{item.description}:{item.until}:{item.started_at}".encode()
        ).hexdigest()[:12]
        candidate = f"{prefix}-{index}-{digest}"
    token = candidate
    suffix = 2
    while token in used:
        token = f"{candidate[: _MAX_TOKEN_LEN - 8]}-{suffix}"
        suffix += 1
    used.add(token)
    return token


def shell_task(shell: ShellInfo) -> BackgroundTask:
    return BackgroundTask(
        task_id=f"shell:{shell.id}",
        kind="shell",
        source="platform",
        harness=None,
        status="running",
        label=shell.name,
        started_at=shell.created_at,
        uptime_seconds=shell.uptime_seconds,
        expires_at=shell.expires_at,
        inspectable=shell.id >= 0,
        shell_session_id=shell.id if shell.id >= 0 else None,
    )


def harness_command_task(
    item: BackgroundItem,
    *,
    harness: Harness,
    index: int,
    used_tokens: set[str],
) -> BackgroundTask:
    token = _unique_harness_token(item, prefix="cmd", index=index, used=used_tokens)
    return BackgroundTask(
        task_id=f"harness:{token}",
        kind="shell",
        source="harness",
        harness=harness,
        status="running",
        label=item.description,
        started_at=_epoch_to_utc(item.started_at),
        uptime_seconds=None,
        expires_at=_epoch_to_utc(item.until),
        inspectable=False,
        shell_session_id=None,
    )


def harness_worker_item(
    item: BackgroundItem,
    *,
    harness: Harness,
    index: int,
    used_tokens: set[str],
) -> MeivaWorker:
    token = _unique_harness_token(item, prefix="agent", index=index, used=used_tokens)
    started_at = _epoch_to_utc(item.started_at)
    return MeivaWorker(
        id=None,
        external_id=token,
        source="harness",
        label=item.description,
        status=AgentStatus.RUNNING,
        harness=harness,
        last_active_at=started_at,
        started_at=started_at,
        active_shells_count=0,
        active_schedules_count=0,
        active_workers_count=item.active_workers_count,
    )


def harness_schedule_item(
    item: BackgroundItem,
    *,
    harness: Harness,
    agent_id: int,
    machine: str,
    index: int,
    used_tokens: set[str],
) -> InspectorScheduleInfo:
    token = _unique_harness_token(item, prefix="sched", index=index, used=used_tokens)
    trigger_kind = "cron" if item.kind is BackgroundKind.CRON else "at"
    until_dt = _epoch_to_utc(item.until)
    return InspectorScheduleInfo(
        id=None,
        external_id=token,
        source="harness",
        harness=harness,
        name=item.description,
        enabled=True,
        status="scheduled",
        trigger_kind=trigger_kind,
        run_at=until_dt if trigger_kind == "at" else None,
        next_launch_at=until_dt,
        owner_agent_id=agent_id,
        created_by_agent_id=agent_id,
        machine=machine,
    )


def project_background_work(
    shells: tuple[list[ShellInfo], bool],
    workers: list[MeivaWorker],
    *,
    harness_background: AgentHarnessBackground | None = None,
    agent_harness: Harness = Harness.MEIVA,
    now: float | None = None,
) -> InspectorBackgroundWork:
    tasks = [shell_task(shell) for shell in shells[0]]
    combined_workers = list(workers)
    if harness_background is not None:
        resolved_harness = _resolve_harness(harness_background.harness, agent_harness)
        pending_items = (
            harness_background.pending_at(now).items
            if now is not None
            else harness_background.items
        )
        cmd_tokens: set[str] = set()
        worker_tokens: set[str] = set()
        for index, item in enumerate(pending_items):
            if item.kind is BackgroundKind.COMMAND:
                tasks.append(
                    harness_command_task(
                        item, harness=resolved_harness, index=index, used_tokens=cmd_tokens
                    )
                )
            elif item.kind is BackgroundKind.AGENT:
                combined_workers.append(
                    harness_worker_item(
                        item, harness=resolved_harness, index=index, used_tokens=worker_tokens
                    )
                )
    return InspectorBackgroundWork(
        tasks=tasks,
        meiva_workers=combined_workers,
        shells_available=shells[1],
    )


def project_schedules(
    db_schedules: list[InspectorScheduleInfo],
    *,
    harness_background: AgentHarnessBackground | None = None,
    agent_harness: Harness = Harness.MEIVA,
    agent_id: int,
    machine: str,
    now: float | None = None,
) -> list[InspectorScheduleInfo]:
    if harness_background is None:
        return db_schedules
    resolved_harness = _resolve_harness(harness_background.harness, agent_harness)
    pending_items = (
        harness_background.pending_at(now).items if now is not None else harness_background.items
    )
    sched_tokens: set[str] = set()
    harness_schedules = [
        harness_schedule_item(
            item,
            harness=resolved_harness,
            agent_id=agent_id,
            machine=machine,
            index=index,
            used_tokens=sched_tokens,
        )
        for index, item in enumerate(pending_items)
        if item.kind in SCHEDULE_BACKGROUND_KINDS
    ]
    if not harness_schedules:
        return db_schedules

    combined = [*db_schedules, *harness_schedules]
    combined.sort(
        key=lambda sched: (
            _SCHEDULE_STATUS_ORDER.get(sched.status, 4),
            sched.next_launch_at is None,
            sched.next_launch_at.timestamp() if sched.next_launch_at is not None else 0.0,
            0 if sched.source == "platform" else 1,
            -(sched.id or 0),
        )
    )
    return combined
