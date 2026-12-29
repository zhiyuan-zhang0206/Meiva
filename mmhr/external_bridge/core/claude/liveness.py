"""Track the background work and timers that one Claude Code record starts and ends."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import tzinfo

from base.api_contracts.host.transport.external_bridge import BridgeBackgroundItem
from base.clock.recurring import cron_fire_after
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.claude.inbound import ScheduledWork, cron_zone_name
from base.lm.harness.session import BackgroundKind, describe

LABEL_LIMIT = 120
_MAX_COMPLETED_TASKS = 4096
_TERMINAL_TASK_STATUSES = frozenset(
    {"completed", "failed", "killed", "stopped", "cancelled", "canceled", "error"}
)
_NOTIFICATION = re.compile(r"<task-notification>(.*?)</task-notification>", re.DOTALL)
_NOTIFICATION_TAG = re.compile(r"<(task-id|tool-use-id|status)>(.*?)</\1>", re.DOTALL)
# A sub-agent's record has no `toolUseResult`: what a call started is in the text of its result.
_BACKGROUNDED = re.compile(r"^Command [^\n]{0,80}?background[^\n]{0,80}?ID: ([\w-]+)")
_MONITORING = re.compile(r"^Monitor started \(task ([\w-]+)")
_STOPPED = re.compile(r'"task_id":\s*"([\w-]+)"')
_ASYNC_LAUNCH = "Async agent launched successfully"
_AGENT_TOOLS = frozenset({"Agent", "Task"})
_MONITOR_TIMEOUT_MS = 300_000


def _before(started_at: float | None, since: float | None) -> bool:
    return since is not None and started_at is not None and started_at < since


def _opt_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _call_description(name: str, raw_input: object) -> str:
    if is_object_dict(raw_input):
        for key in ("description", "command", "prompt", "subagent_type"):
            found = _opt_str(raw_input.get(key))
            if found is not None:
                return describe(found, limit=LABEL_LIMIT)
    return describe(name, limit=LABEL_LIMIT)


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
class _Call:
    name: str
    description: str
    timeout_ms: float
    persistent: bool


def _call(name: str, raw_input: object) -> _Call:
    fields = raw_input if is_object_dict(raw_input) else {}
    timeout = fields.get("timeout_ms")
    return _Call(
        name,
        _call_description(name, raw_input),
        timeout if isinstance(timeout, int | float) else _MONITOR_TIMEOUT_MS,
        fields.get("persistent") is True,
    )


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


def _result_from_text(call: _Call | None, text: str) -> Mapping[str, object]:
    """The `toolUseResult` fields this tracker reads, from the text a result shows the model."""
    match call.name if call is not None else None:
        case "Bash" if found := _BACKGROUNDED.match(text):
            return {"backgroundTaskId": found.group(1)}
        case "Monitor" if (found := _MONITORING.match(text)) and call is not None:
            return {
                "taskId": found.group(1),
                "timeoutMs": call.timeout_ms,
                "persistent": call.persistent,
            }
        case "TaskStop" if found := _STOPPED.search(text):
            return {"task_id": found.group(1)}
        case _:
            return {}


def _remember(mapping: dict[str, float], key: str, ts: float) -> None:
    mapping[key] = ts
    while len(mapping) > _MAX_COMPLETED_TASKS:
        del mapping[next(iter(mapping))]


@dataclass(slots=True)
class ClaudeLivenessTracker:
    """Incrementally observe one record: background shells, monitors, timers, and ended tasks."""

    cron_zone: tzinfo | None = None  # the zone the CLI evaluates cron expressions in
    _calls: dict[str, _Call] = field(default_factory=dict, init=False)
    _bg_commands: dict[str, _TrackedTask] = field(default_factory=dict, init=False)
    # Task and tool-use ids that a notice reports ended, and when.
    _completed_tasks: dict[str, float] = field(default_factory=dict, init=False)
    # Sub-agent calls that returned: its parent stopped waiting for a foreground one.
    _returned_calls: dict[str, float] = field(default_factory=dict, init=False)
    _monitors: dict[str, _Monitor] = field(default_factory=dict, init=False)
    _schedules: ScheduledWork = field(default_factory=ScheduledWork, init=False)
    # The newest prompt or interrupt: no foreground call from before it is still waited for.
    prompted_at: float | None = field(default=None, init=False)

    def clear(self) -> None:
        self.prompted_at = None
        self._calls.clear()
        self._bg_commands.clear()
        self._completed_tasks.clear()
        self._returned_calls.clear()
        self._monitors.clear()
        self._schedules = ScheduledWork()

    def endings(self) -> Iterator[tuple[str, float]]:
        """The ids this record reports ended (tasks, tool uses, returned sub-agent calls), when."""
        yield from self._completed_tasks.items()
        yield from self._returned_calls.items()

    def _task(
        self, item_id: str, call_id: str, *, fallback_label: str, ts: float | None
    ) -> _TrackedTask:
        call = self._calls.get(call_id)
        return _TrackedTask(
            item_id=item_id,
            call_id=call_id,
            description=call.description if call else describe(fallback_label, limit=LABEL_LIMIT),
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
                self._calls[call_id] = _call(name, raw_input)
                if is_object_dict(raw_input):
                    self._schedules = self._schedules.tool_used(call_id, name, raw_input)

    def _finish(self, finished: list[str], *, ts: float | None) -> None:
        for ident in finished:
            _remember(self._completed_tasks, ident, ts or 0.0)
        for task_id, monitor in list(self._monitors.items()):
            if task_id in finished or monitor.task.call_id in finished:
                del self._monitors[task_id]

    def _schedule_result(
        self, call: str, block: Mapping[str, object], result: object, *, now: float
    ) -> None:
        is_error = block.get("is_error") is True
        fields = self._schedules.call_input(call, "CronCreate")
        # The CLI refuses an expression that never matches, and there is no fire to look for.
        cron = None if fields is None or is_error else fields.get("cron")
        fire = (
            cron_fire_after(cron, now, self.cron_zone)
            if isinstance(cron, str) and self.cron_zone is not None
            else None
        )
        self._schedules = self._schedules.tool_returned(
            call,
            content=_content_text(block.get("content")),
            is_error=is_error,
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
        used, text = self._calls.get(call), _content_text(block.get("content"))
        if used is not None and used.name in _AGENT_TOOLS:
            launched = is_object_dict(result) and result.get("isAsync") is True
            if not launched and not text.startswith(_ASYNC_LAUNCH):
                _remember(self._returned_calls, call, ts or 0.0)
        if not is_object_dict(result):
            result = _result_from_text(used, text)
        # A stopped task (`TaskStop`) may get no completion notice.
        stopped = _opt_str(result.get("task_id"))
        if stopped is not None:
            _ = self._monitors.pop(stopped, None)
            _remember(self._completed_tasks, stopped, ts or 0.0)
        self._observe_monitor(result, call, ts=ts)
        command = _opt_str(result.get("backgroundTaskId"))
        if command is not None:
            self._bg_commands[command] = self._task(
                command, call, fallback_label=f"command ({command})", ts=ts
            )

    def observe_row(self, raw: Mapping[str, object], *, ts: float | None) -> None:
        text = _notification_text(raw)
        if text:
            self._finish(_finished_ids(text), ts=ts)
        elif raw.get("type") == "assistant":
            self._observe_assistant(raw)
        elif raw.get("type") == "user":
            # A timer that fired opens its own turn with this row.
            if raw.get("isMeta") is True and raw.get("turnOrigin") == "scheduled":
                if ts is not None:
                    self._schedules, _ = self._schedules.fired(ts)
                return
            if raw.get("isMeta") is not True and not _result_block(raw):
                self.prompted_at = ts
            self._observe_tool_result(raw, ts=ts)

    def has_commands(self) -> bool:
        return bool(self._bg_commands)

    def monitor_items(
        self,
        now: float,
        since: float | None,
        ended: Mapping[str, float],
        *,
        parent_id: str | None,
    ) -> list[BridgeBackgroundItem]:
        """Running monitors. `ended` covers all of the session's records: a notice may land in any."""
        return [
            BridgeBackgroundItem(
                kind="command",
                item_id=task.item_id,
                parent_id=parent_id,
                description=task.description,
                started_at=task.started_at,
                until=monitor.until,
            )
            for monitor in self._monitors.values()
            if not _before((task := monitor.task).started_at, since)
            and (monitor.until is None or monitor.until > now)
            and task.item_id not in ended
            and task.call_id not in ended
        ]

    def _next_fire(self, cron: str, after: float) -> float | None:
        return None if self.cron_zone is None else cron_fire_after(cron, after, self.cron_zone)

    def schedule_items(
        self, now: float, since: float | None, *, parent_id: str | None
    ) -> list[BridgeBackgroundItem]:
        return [
            BridgeBackgroundItem(
                kind="wakeup" if item.kind is BackgroundKind.WAKEUP else "cron",
                item_id=item.item_id,
                parent_id=parent_id,
                description=item.description,
                started_at=item.started_at,
                until=item.until,
                scheduled_at=item.scheduled_at,
                cron_expr=item.cron_expr,
                timezone=item.timezone,
            )
            for item in self._schedules.reported_at(
                now, self._next_fire, timezone=cron_zone_name(self.cron_zone)
            )
            if not (item.kind is BackgroundKind.WAKEUP and _before(item.started_at, since))
        ]

    def command_items(
        self, running: frozenset[str], *, parent_id: str | None
    ) -> list[BridgeBackgroundItem]:
        return [
            BridgeBackgroundItem(
                kind="command",
                item_id=task.item_id,
                parent_id=parent_id,
                description=task.description,
                started_at=task.started_at,
            )
            for task in self._bg_commands.values()
            if task.item_id in running
        ]
