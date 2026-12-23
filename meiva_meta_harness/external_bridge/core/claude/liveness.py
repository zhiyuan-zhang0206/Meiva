"""Track live background work and session timers for Claude Code sessions."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path

from base.api_contracts.external_bridge.wire import (
    MAX_BRIDGE_BACKGROUND_ITEMS,
    BridgeBackgroundItem,
)
from base.clock.recurring import cron_fire_after
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.inbound import ScheduledWork
from base.lm.harness.session import BackgroundKind, describe

_LABEL_LIMIT = 120
_MAX_COMPLETED_TASKS = 4096
_TERMINAL_TASK_STATUSES = frozenset(
    {"completed", "failed", "killed", "stopped", "cancelled", "canceled", "error"}
)
_NOTIFICATION = re.compile(r"<task-notification>(.*?)</task-notification>", re.DOTALL)
_NOTIFICATION_TAG = re.compile(r"<(task-id|tool-use-id|status)>(.*?)</\1>", re.DOTALL)


def _before(started_at: float | None, since: float | None) -> bool:
    return since is not None and started_at is not None and started_at < since


def _opt_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _call_description(name: str, raw_input: object) -> str:
    if is_object_dict(raw_input):
        for key in ("description", "command", "prompt", "subagent_type"):
            found = _opt_str(raw_input.get(key))
            if found is not None:
                return describe(found, limit=_LABEL_LIMIT)
    return describe(name, limit=_LABEL_LIMIT)


@dataclass(frozen=True, slots=True)
class _TrackedTask:
    item_id: str
    call_id: str
    description: str
    started_at: float | None


@dataclass(frozen=True, slots=True)
class _Monitor:
    task: _TrackedTask
    until: float | None  # None for a persistent monitor


@dataclass(frozen=True, slots=True)
class _SubagentMeta:
    agent_id: str
    parent_agent_id: str | None
    tool_use_id: str | None
    description: str
    finished: bool
    stopped_by_user: bool


def _read_subagent_metas(subagents_dir: Path | None) -> dict[str, _SubagentMeta]:
    if subagents_dir is None or not subagents_dir.is_dir():
        return {}
    metas: dict[str, _SubagentMeta] = {}
    for meta_path in sorted(subagents_dir.glob("agent-*.meta.json")):
        agent_id = meta_path.name.removesuffix(".meta.json").removeprefix("agent-")
        if not agent_id:
            continue
        try:
            raw = object_of(json.loads, meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not is_object_dict(raw):
            continue
        label = _opt_str(raw.get("description")) or _opt_str(raw.get("name"))
        agent_type = _opt_str(raw.get("agentType"))
        desc = (
            f"{label} ({agent_id})"
            if label is not None
            else (
                f"{agent_type} ({agent_id})"
                if agent_type is not None
                else f"sub-agent ({agent_id})"
            )
        )
        metas[agent_id] = _SubagentMeta(
            agent_id=agent_id,
            parent_agent_id=_opt_str(raw.get("parentAgentId")),
            tool_use_id=_opt_str(raw.get("toolUseId")),
            description=describe(desc, limit=_LABEL_LIMIT),
            finished=raw.get("finished") is True,
            stopped_by_user=raw.get("stoppedByUser") is True,
        )
    return metas


def _count_active_descendants(
    root_id: str,
    children_by_parent: Mapping[str, list[str]],
    metas: Mapping[str, _SubagentMeta],
    completed: frozenset[str],
) -> int:
    visited: set[str] = {root_id}
    stack = list(children_by_parent.get(root_id, ()))
    active = 0
    while stack:
        child_id = stack.pop()
        if child_id in visited:
            continue
        visited.add(child_id)
        meta = metas.get(child_id)
        if meta is None or meta.finished or meta.stopped_by_user:
            continue
        if child_id in completed or (
            meta.tool_use_id is not None and meta.tool_use_id in completed
        ):
            continue
        active += 1
        stack.extend(children_by_parent.get(child_id, ()))
    return active


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not is_object_list(content):
        return ""
    return "\n".join(
        text
        for block in content
        if is_object_dict(block)
        and block.get("type") == "text"
        and isinstance(text := block.get("text"), str)
    )


def _notification_text(raw: Mapping[str, object]) -> str:
    """The completion notices of a row. Claude Code writes one as a user row when the session was
    idle, and as a queue entry and a `queued_command` attachment when a turn was running."""
    match raw.get("type"):
        case "user":
            origin, message = raw.get("origin"), raw.get("message")
            if is_object_dict(origin) and origin.get("kind") == "task-notification":
                return _content_text(message.get("content")) if is_object_dict(message) else ""
        case "attachment":
            attached = raw.get("attachment")
            if is_object_dict(attached) and attached.get("commandMode") == "task-notification":
                return _content_text(attached.get("prompt"))
        case "queue-operation":
            text = _content_text(raw.get("content"))
            if raw.get("operation") == "enqueue" and text.startswith("<task-notification>"):
                return text
        case _:
            pass
    return ""


def _finished_ids(text: str) -> list[str]:
    """The task and tool-use ids of every notice in `text` that reports an ended task."""
    found: list[str] = []
    for block in _NOTIFICATION.finditer(text):
        tags: dict[str, str] = {}
        for match in _NOTIFICATION_TAG.finditer(block.group(1)):
            _ = tags.setdefault(match.group(1), match.group(2).strip())
        if tags.get("status", "").lower() in _TERMINAL_TASK_STATUSES:
            found.extend(tags[key] for key in ("task-id", "tool-use-id") if key in tags)
    return found


def _result_block(raw: Mapping[str, object]) -> Mapping[str, object]:
    message = raw.get("message")
    content = message.get("content") if is_object_dict(message) else None
    if is_object_list(content):
        for block in content:
            if is_object_dict(block) and block.get("type") == "tool_result":
                return block
    return {}


@dataclass(slots=True)
class ClaudeLivenessTracker:
    """Incrementally observe background shells, monitors, async subagents, timers, and ends."""

    cron_zone: tzinfo | None = None  # the zone the CLI evaluates cron expressions in
    _call_labels: dict[str, str] = field(default_factory=dict, init=False)
    _bg_commands: dict[str, _TrackedTask] = field(default_factory=dict, init=False)
    _bg_agents: dict[str, _TrackedTask] = field(default_factory=dict, init=False)
    _completed_tasks: dict[str, None] = field(default_factory=dict, init=False)
    _monitors: dict[str, _Monitor] = field(default_factory=dict, init=False)
    _schedules: ScheduledWork = field(default_factory=ScheduledWork, init=False)

    def clear(self) -> None:
        self._call_labels.clear()
        self._bg_commands.clear()
        self._bg_agents.clear()
        self._completed_tasks.clear()
        self._monitors.clear()
        self._schedules = ScheduledWork()

    def _mark_completed(self, task_id: str) -> None:
        self._completed_tasks[task_id] = None
        while len(self._completed_tasks) > _MAX_COMPLETED_TASKS:
            del self._completed_tasks[next(iter(self._completed_tasks))]

    def _task(
        self, item_id: str, call_id: str, *, fallback_label: str, ts: float | None
    ) -> _TrackedTask:
        label = self._call_labels.get(call_id)
        return _TrackedTask(
            item_id=item_id,
            call_id=call_id,
            description=label or describe(fallback_label, limit=_LABEL_LIMIT),
            started_at=ts,
        )

    def _observe_assistant(self, raw: Mapping[str, object]) -> None:
        message = raw.get("message")
        content = message.get("content") if is_object_dict(message) else None
        if not is_object_list(content):
            return
        for block in content:
            if not is_object_dict(block) or block.get("type") != "tool_use":
                continue
            call_id = _opt_str(block.get("id"))
            name = _opt_str(block.get("name"))
            if call_id is not None and name is not None:
                raw_input = block.get("input")
                self._call_labels[call_id] = _call_description(name, raw_input)
                if is_object_dict(raw_input):
                    self._schedules = self._schedules.tool_used(call_id, name, raw_input)

    def _finish(self, finished: list[str]) -> None:
        for ident in finished:
            self._mark_completed(ident)
        for agent_id, task in list(self._bg_agents.items()):
            if agent_id in finished or task.call_id in finished:
                del self._bg_agents[agent_id]
        for task_id, monitor in list(self._monitors.items()):
            if task_id in finished or monitor.task.call_id in finished:
                del self._monitors[task_id]

    def _schedule_result(
        self, call: str, block: Mapping[str, object], result: object, *, now: float
    ) -> None:
        fields = self._schedules.call_input(call, "CronCreate")
        cron = None if fields is None else fields.get("cron")
        fire = (
            cron_fire_after(cron, now, self.cron_zone)
            if isinstance(cron, str) and self.cron_zone is not None
            else None
        )
        self._schedules = self._schedules.tool_returned(
            call,
            content=_content_text(block.get("content")),
            is_error=block.get("is_error") is True,
            structured=result if is_object_dict(result) else None,
            now=now,
            fire_fallback=fire,
        )

    def _observe_monitor(
        self, result: Mapping[str, object], call: str, *, ts: float | None
    ) -> None:
        task_id = _opt_str(result.get("taskId"))
        timeout = result.get("timeoutMs")
        if task_id is None or not isinstance(timeout, int | float):
            return
        until = None
        if result.get("persistent") is not True and ts is not None:
            until = ts + timeout / 1000
        task = self._task(task_id, call, fallback_label=f"monitor ({task_id})", ts=ts)
        self._monitors[task_id] = _Monitor(task, until)

    def _observe_tool_result(self, raw: Mapping[str, object], *, ts: float | None) -> None:
        result = raw.get("toolUseResult")
        block = _result_block(raw)
        call = _opt_str(block.get("tool_use_id")) or _opt_str(raw.get("sourceToolUseID")) or ""
        if ts is not None:
            self._schedule_result(call, block, result, now=ts)
        if not is_object_dict(result):
            return
        # A stopped task (`TaskStop`) may get no completion notice.
        stopped = _opt_str(result.get("task_id"))
        if stopped is not None:
            _ = self._monitors.pop(stopped, None)
        self._observe_monitor(result, call, ts=ts)
        command = _opt_str(result.get("backgroundTaskId"))
        if command is not None:
            self._bg_commands[command] = self._task(
                command, call, fallback_label=f"command ({command})", ts=ts
            )
        # A message to a finished sub-agent starts it again.
        resumed = _opt_str(result.get("resumedAgentId"))
        agent_id = resumed or _opt_str(result.get("agentId"))
        if agent_id is None or (resumed is None and result.get("isAsync") is not True):
            return
        if resumed is not None:
            _ = self._completed_tasks.pop(resumed, None)
        if agent_id not in self._completed_tasks and call not in self._completed_tasks:
            self._bg_agents[agent_id] = self._task(
                agent_id, call, fallback_label=f"sub-agent ({agent_id})", ts=ts
            )

    def observe_row(self, raw: Mapping[str, object], *, ts: float | None) -> None:
        text = _notification_text(raw)
        if text:
            self._finish(_finished_ids(text))
        elif raw.get("type") == "assistant":
            self._observe_assistant(raw)
        elif raw.get("type") == "user":
            # A timer that fired opens its own turn with this row.
            if raw.get("isMeta") is True and raw.get("turnOrigin") == "scheduled":
                if ts is not None:
                    self._schedules, _ = self._schedules.fired(ts)
                return
            self._observe_tool_result(raw, ts=ts)

    def has_commands(self) -> bool:
        return bool(self._bg_commands)

    def background_items(
        self,
        *,
        subagents_dir: Path | None,
        session_active: bool,
        running_commands: frozenset[str],
        agents_since: float | None,
        now: float,
    ) -> tuple[BridgeBackgroundItem, ...]:
        """Return currently active background commands, subagents, and session timers.

        Nothing runs or fires without the session process, so an unowned session on disk
        reports no items. A command runs while `running_commands` holds its id. Sub-agents,
        monitors and wakeups live inside the session process, so the record decides, and one
        started before `agents_since`, when the oldest owning process began, ended with an
        earlier process. A resume restores session crons, so only their own end removes them.
        """
        if not session_active:
            return ()
        items = [
            *self._command_items(running_commands),
            *self._agent_items(subagents_dir, agents_since),
            *self._monitor_items(now, agents_since),
            *self._schedule_items(now, agents_since),
        ]
        return tuple(items[:MAX_BRIDGE_BACKGROUND_ITEMS])

    def _monitor_items(self, now: float, since: float | None) -> list[BridgeBackgroundItem]:
        return [
            BridgeBackgroundItem(
                kind="command",
                item_id=task.item_id,
                description=task.description,
                started_at=task.started_at,
                until=monitor.until,
                has_live_background=True,
            )
            for monitor in self._monitors.values()
            if not _before((task := monitor.task).started_at, since)
            and (monitor.until is None or monitor.until > now)
        ]

    def _next_fire(self, cron: str, after: float) -> float | None:
        return None if self.cron_zone is None else cron_fire_after(cron, after, self.cron_zone)

    def _schedule_items(self, now: float, since: float | None) -> list[BridgeBackgroundItem]:
        return [
            BridgeBackgroundItem(
                kind="wakeup" if item.kind is BackgroundKind.WAKEUP else "cron",
                item_id=item.item_id,
                description=item.description,
                started_at=item.started_at,
                until=item.until,
                scheduled_at=item.scheduled_at,
                has_live_schedule=True,
            )
            for item in self._schedules.reported_at(now, self._next_fire)
            if not (item.kind is BackgroundKind.WAKEUP and _before(item.started_at, since))
        ]

    def _command_items(self, running: frozenset[str]) -> list[BridgeBackgroundItem]:
        return [
            BridgeBackgroundItem(
                kind="command",
                item_id=task.item_id,
                description=task.description,
                started_at=task.started_at,
                has_live_background=True,
            )
            for task in self._bg_commands.values()
            if task.item_id in running
        ]

    def _agent_items(
        self, subagents_dir: Path | None, since: float | None
    ) -> list[BridgeBackgroundItem]:
        metas = _read_subagent_metas(subagents_dir) if self._bg_agents else {}
        children_by_parent: dict[str, list[str]] = defaultdict(list)
        for meta in metas.values():
            if meta.parent_agent_id is not None:
                children_by_parent[meta.parent_agent_id].append(meta.agent_id)
        completed = frozenset(self._completed_tasks)
        items: list[BridgeBackgroundItem] = []
        for agent_id, task in self._bg_agents.items():
            meta = metas.get(agent_id)
            if _before(task.started_at, since) or (
                meta is not None and (meta.finished or meta.stopped_by_user)
            ):
                continue
            descendants = _count_active_descendants(agent_id, children_by_parent, metas, completed)
            items.append(
                BridgeBackgroundItem(
                    kind="agent",
                    item_id=agent_id,
                    description=meta.description if meta is not None else task.description,
                    started_at=task.started_at,
                    working=True,
                    has_live_background=True,
                    active_descendants_count=descendants,
                )
            )
        return items
