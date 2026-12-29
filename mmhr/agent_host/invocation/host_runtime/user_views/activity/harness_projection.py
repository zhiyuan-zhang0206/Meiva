"""Pure projections from harness `BackgroundItem`s and platform shells into live roster models."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

from base.api_contracts.conversation.chat.live_chat import ActiveSchedule, LiveDescendant, LiveShell
from base.api_contracts.host.capabilities.host_capability_wire.sessions.results import (
    ShellSessionRow,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.agent_liveness import derive_state
from base.lm.harness.session import BackgroundItem, BackgroundKind

_STATUS_ORDER = {"running": 0, "error": 1, "paused": 2, "scheduled": 3}
_SCHEDULE_KINDS = (BackgroundKind.SCHEDULE, BackgroundKind.CRON, BackgroundKind.WAKEUP)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_MAX_TOKEN_LEN = 112


def with_harness_activity(
    worker: LiveDescendant, harness_items: tuple[BackgroundItem, ...], *, harness: Harness
) -> LiveDescendant:
    shells = (*(worker.shells or ()), *harness_shells(harness_items, harness=harness))
    schedules = combine_schedules(worker.active_schedules, harness_items)
    active_shells = worker.active_shells_count + sum(
        item.kind is BackgroundKind.COMMAND and item.parent_id is None for item in harness_items
    )
    turn = has_turn(harness_items)
    working = worker.working if worker.working is not None else worker.status == "running"
    reachable = worker.liveness != "unavailable"
    is_active = working or bool(schedules) or active_shells > 0 or turn
    return worker.model_copy(
        update={
            "status": "running" if working else "idling",
            "working": working,
            "active": is_active,
            "liveness": derive_state(reachable=reachable, working=working, active=is_active),
            "has_live_background": turn,
            "shells": shells or None,
            "active_schedules": schedules,
            "active_shells_count": active_shells,
            "active_schedules_count": len(schedules or ()),
        }
    )


def has_turn(items: tuple[BackgroundItem, ...]) -> bool:
    return any(item.kind is BackgroundKind.TURN and item.parent_id is None for item in items)


def _unique_harness_token(item: BackgroundItem, *, prefix: str, index: int, used: set[str]) -> str:
    candidate = ""
    if item.item_id:
        candidate = _SAFE_TOKEN_RE.sub("-", item.item_id.strip()).strip("-")[:_MAX_TOKEN_LEN]
    if not candidate:
        digest = sha256(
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


def _epoch_to_utc(epoch: float | None) -> datetime | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC)


def platform_shell(row: ShellSessionRow) -> LiveShell:
    return LiveShell(
        task_id=f"shell:{row.session_id}",
        kind="shell",
        source="platform",
        harness=None,
        status="running",
        label=row.label,
        started_at=row.created_at,
        inspectable=False,
        uptime_seconds=None,
        shell_session_id=row.session_id,
        expires_at=row.expires_at,
    )


def harness_shells(
    harness_items: tuple[BackgroundItem, ...], *, harness: Harness, owner: str | None = None
) -> tuple[LiveShell, ...]:
    """The commands that `owner`, a sub-agent's item id (None: the session), started."""
    used: set[str] = set()
    items: list[LiveShell] = []
    for index, item in enumerate(harness_items):
        if item.kind is not BackgroundKind.COMMAND or item.parent_id != owner:
            continue
        token = _unique_harness_token(item, prefix="cmd", index=index, used=used)
        items.append(
            LiveShell(
                task_id=f"harness:{token}",
                kind="shell",
                source="harness",
                harness=harness,
                status="running",
                label=item.description,
                started_at=_epoch_to_utc(item.started_at),
                inspectable=False,
                uptime_seconds=None,
                shell_session_id=None,
                expires_at=_epoch_to_utc(item.until),
            )
        )
    return tuple(items)


def harness_descendants(
    harness_items: tuple[BackgroundItem, ...], *, harness: Harness, node: str
) -> tuple[LiveDescendant, ...]:
    used: set[str] = set()
    agents = [
        (item, _unique_harness_token(item, prefix="agent", index=index, used=used))
        for index, item in enumerate(harness_items)
        if item.kind is BackgroundKind.AGENT
    ]
    tokens = {item.item_id: token for item, token in agents if item.item_id is not None}
    return tuple(
        _harness_descendant(
            item,
            token,
            parent_token=None if item.parent_id is None else tokens.get(item.parent_id),
            own=()
            if item.item_id is None
            else tuple(one for one in harness_items if one.parent_id == item.item_id),
            harness=harness,
            node=node,
        )
        for item, token in agents
    )


def _harness_descendant(
    item: BackgroundItem,
    token: str,
    *,
    parent_token: str | None,
    own: tuple[BackgroundItem, ...],
    harness: Harness,
    node: str,
) -> LiveDescendant:
    """The row of one harness sub-agent; `own` is what it started itself."""
    shells = harness_shells(own, harness=harness, owner=item.item_id)
    schedules = combine_schedules(None, tuple(replace(one, parent_id=None) for one in own))
    started_at = _epoch_to_utc(item.started_at)
    return LiveDescendant(
        source="harness",
        agent=None,
        external_id=token,
        alias=None,
        parent_id=parent_token,
        label=item.description,
        status="running" if item.working else "idling",
        harness=harness,
        node=node,
        model=None,
        started_at=started_at,
        last_active_at=started_at,
        display_to_user=False,
        shells=shells or None,
        active_schedules=schedules,
        active_shells_count=len(shells),
        active_schedules_count=len(schedules or ()),
        working=item.working,
        has_live_background=any(one.kind is BackgroundKind.TURN for one in own),
    )


def combine_schedules(
    platform: tuple[ActiveSchedule, ...] | None, harness_items: tuple[BackgroundItem, ...]
) -> tuple[ActiveSchedule, ...] | None:
    harness_rows: dict[str, ActiveSchedule] = {}
    for index, item in enumerate(harness_items):
        if item.kind in _SCHEDULE_KINDS and item.parent_id is None:
            row = _harness_schedule(index, item)
            harness_rows[row.external_id or ""] = row
    if platform is None and not harness_rows:
        return None
    return tuple(sorted((*(platform or ()), *harness_rows.values()), key=_schedule_order))


def _harness_schedule(index: int, item: BackgroundItem) -> ActiveSchedule:
    identity = f"id:{item.item_id}" if item.item_id else f"observed:{index}:{item.kind.value}"
    scheduled_at = _epoch_to_utc(item.scheduled_at)
    trigger = "cron" if item.cron_expr else "at" if scheduled_at is not None else None
    raw_name = (item.description or "").strip()[:1024]
    return ActiveSchedule(
        id=None,
        external_id=sha256(identity.encode()).hexdigest(),
        source="harness",
        name=raw_name or "Harness schedule",
        status="scheduled",
        trigger_kind=trigger,
        cron_expr=item.cron_expr,
        interval_seconds=None,
        run_at=scheduled_at if trigger == "at" else None,
        timezone=item.timezone,
        next_launch_at=scheduled_at,
        expires_at=_epoch_to_utc(item.until),
    )


def _schedule_order(row: ActiveSchedule) -> tuple[int, bool, float, int, str]:
    next_launch = row.next_launch_at
    return (
        _STATUS_ORDER[row.status],
        next_launch is None,
        next_launch.timestamp() if next_launch is not None else 0,
        -(row.id or 0),
        row.external_id or "",
    )
