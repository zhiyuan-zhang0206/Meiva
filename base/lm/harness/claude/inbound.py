from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import tzinfo
from enum import StrEnum
from zoneinfo import ZoneInfo

from base.api_contracts.harness.arp.events import ArpEvent, AssistantText, SessionStarted, ToolUse
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.session import BackgroundItem, BackgroundKind, describe


# meiva:note
# What one inbound CLI stream-json frame means to the session, dispatched by
# `(type, subtype)`. Unknown top-level types and unknown `system` subtypes stay
# `SESSION` no-ops so newer CLI builds cannot open spurious turns.
# meiva:link base/lm/harness/claude/docs/claude.md
class MessageKind(StrEnum):
    RESULT = "result"
    TASK_NOTIFICATION = "task-notification"
    TASK_STARTED = "task-started"
    TASK_UPDATED = "task-updated"
    SESSION = "session"
    TURN = "turn"


def message_kind(message: Mapping[str, object]) -> MessageKind:
    frame_type = message.get("type")
    if frame_type == "result":
        return MessageKind.RESULT
    if frame_type == "system":
        subtype = message.get("subtype")
        if subtype == "task_notification":
            return MessageKind.TASK_NOTIFICATION
        if subtype == "task_started":
            return MessageKind.TASK_STARTED
        if subtype == "task_updated":
            return MessageKind.TASK_UPDATED
        # meiva:note
        # Hook reports, task progress, init, compact_boundary and any future
        # system subtype belong to the session and never open a turn.
        # meiva:link base/lm/harness/claude/docs/claude.md
        return MessageKind.SESSION
    if frame_type in ("assistant", "user", "stream_event"):
        return MessageKind.TURN
    return MessageKind.SESSION


# meiva:note
# A user message is either the result of a tool the model called (content of the
# running turn) or the CLI's echo of an input that entered the conversation.
# Only the first carries `tool_result` blocks in `message.content`.
# meiva:link base/lm/harness/claude/docs/claude.md
def is_tool_result(message: Mapping[str, object]) -> bool:
    content = _message_body(message).get("content")
    return is_object_list(content) and any(
        is_object_dict(block) and block.get("type") == "tool_result" for block in content
    )


# meiva:note
# A step is one assistant message that produced text or a tool call: the CLI
# reports one assistant message per model step, and a turn's step count floors
# the `num_turns` its result reports, so a turn that ran tools is never read as
# a single step.
# meiva:link base/lm/harness/claude/docs/claude.md
def counts_as_step(message: Mapping[str, object], events: Sequence[ArpEvent]) -> bool:
    return message.get("type") == "assistant" and any(
        isinstance(event, (AssistantText, ToolUse)) for event in events
    )


# meiva:note
# What a turn's own text is: the assistant's text blocks, in the order they
# streamed. A reasoning block is not the reply, and a tool result the CLI echoes
# back is not either.
# meiva:link base/lm/harness/claude/docs/claude.md
def assistant_texts(events: Sequence[ArpEvent]) -> tuple[str, ...]:
    return tuple(event.text for event in events if isinstance(event, AssistantText))


# meiva:note
# The tasks the CLI says are running: started and not yet reported terminal. A
# task's terminal state can arrive only as an update, with no notification — a
# task stopped through the control request reports `killed` and the notification
# that would have followed is sometimes suppressed — so both messages clear it.
# Clearing is what keeps `close()` from asking the CLI to stop work that already
# ended.
# meiva:link base/lm/harness/claude/docs/background-tasks.md
TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "stopped", "killed"})


@dataclass(frozen=True, slots=True)
class BackgroundTasks:
    task_ids: frozenset[str] = frozenset()
    labels: tuple[tuple[str, BackgroundItem], ...] = ()

    @property
    def open_task_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self.task_ids))

    @property
    def items(self) -> tuple[BackgroundItem, ...]:
        by_id = dict(self.labels)
        return tuple(
            by_id.get(task_id)
            or BackgroundItem(BackgroundKind.COMMAND, f"task {task_id}", item_id=task_id)
            for task_id in self.open_task_ids
        )

    def started(
        self,
        task_id: str,
        *,
        description: str = "",
        task_type: str = "",
        started_at: float | None = None,
    ) -> BackgroundTasks:
        if not task_id:
            return self
        kind = BackgroundKind.AGENT if "agent" in task_type else BackgroundKind.COMMAND
        label = BackgroundItem(
            kind,
            describe(description) or f"task {task_id}",
            item_id=task_id,
            started_at=started_at,
            working=kind is BackgroundKind.AGENT,
        )
        return BackgroundTasks(
            self.task_ids | {task_id},
            (*(entry for entry in self.labels if entry[0] != task_id), (task_id, label)),
        )

    def reported(self, task_id: str) -> BackgroundTasks:
        return BackgroundTasks(
            self.task_ids - {task_id},
            tuple(entry for entry in self.labels if entry[0] != task_id),
        )

    def updated(self, task_id: str, status: str | None) -> BackgroundTasks:
        if status not in TERMINAL_TASK_STATUSES:
            return self
        return self.reported(task_id)


@dataclass(frozen=True, slots=True)
class AwaitedAnswer:
    item: BackgroundItem
    deadline: float


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    session_id: str | None
    model: str | None


def started_identity(
    event: SessionStarted, *, session_id: str | None, model: str | None
) -> SessionIdentity:
    return SessionIdentity(session_id=event.session_id or session_id, model=event.model or model)


# Claude Code v2.1.330+ extended CronCreate / /loop auto-expiry from 7 days to 30 days.
CRON_EXPIRY_SECONDS = 30 * 24 * 3600.0
AFTER_DUE_MARGIN_SECONDS = 180.0
_SCHEDULING_TOOLS = frozenset({"CronCreate", "CronDelete", "CronList", "ScheduleWakeup"})
_CRON_ID = re.compile(r"Scheduled (?:recurring job|one-shot task) (\w+)")
_WAKEUP_DELAY = re.compile(r"\(in (\d+)s\)")
_CRON_LIFETIME = re.compile(r"Auto-expires after (\d+) days")
_PROMPT_LIMIT = 80


def cron_zone_name(zone: tzinfo | None) -> str | None:
    if zone is None:
        return None
    if isinstance(zone, ZoneInfo):
        return zone.key or None
    name = zone.tzname(None)
    return name if isinstance(name, str) and name else None


def _cron_expr(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True, slots=True)
class ScheduledWork:
    calls: tuple[tuple[str, str, Mapping[str, object]], ...] = ()
    jobs: tuple[tuple[str, BackgroundItem], ...] = ()

    def tool_used(
        self, tool_use_id: str, name: str, tool_input: Mapping[str, object]
    ) -> ScheduledWork:
        if name not in _SCHEDULING_TOOLS:
            return self
        return replace(self, calls=(*self.calls, (tool_use_id, name, tool_input)))

    def tool_returned(
        self,
        tool_use_id: str,
        *,
        content: str,
        is_error: bool,
        structured: Mapping[str, object] | None,
        now: float,
        fire_fallback: float | None = None,
    ) -> ScheduledWork:
        call = next((entry for entry in self.calls if entry[0] == tool_use_id), None)
        if call is None:
            return self
        _, name, tool_input = call
        rest = replace(self, calls=tuple(c for c in self.calls if c[0] != tool_use_id))
        if is_error:
            return rest
        result = structured or {}
        if name == "CronCreate":
            return rest._created(tool_use_id, tool_input, content, result, now, fire_fallback)
        if name == "CronDelete":
            gone = tool_input.get("id")
            return rest._without(gone) if isinstance(gone, str) else rest
        if name == "CronList":
            return rest._listed(result, now)
        if tool_input.get("stop") is True:
            return rest._without_wakeups()
        return rest._woken(tool_use_id, tool_input, content, result, now)

    def call_input(self, tool_use_id: str, name: str) -> Mapping[str, object] | None:
        found = next((c for c in self.calls if c[0] == tool_use_id and c[1] == name), None)
        return None if found is None else found[2]

    def pending_at(self, now: float) -> tuple[BackgroundItem, ...]:
        return tuple(item for _, item in self.jobs if item.pending_at(now))

    def reported_at(
        self,
        now: float,
        next_fire: Callable[[str, float], float | None],
        *,
        timezone: str | None = None,
    ) -> tuple[BackgroundItem, ...]:
        """`pending_at`, with each recurring cron's next fire and timezone."""
        reported: list[BackgroundItem] = []
        for item in self.pending_at(now):
            if item.cron_expr is None:
                reported.append(item)
                continue
            fire = next_fire(item.cron_expr, now)
            if fire is not None and not item.pending_at(fire):
                fire = None
            reported.append(replace(item, scheduled_at=fire, timezone=timezone))
        return tuple(reported)

    def fired(self, now: float) -> tuple[ScheduledWork, bool]:
        gone = tuple(job for job in self.jobs if _is_due(job[1], now))
        recurring = any(
            item.kind is BackgroundKind.CRON and item.description.startswith("recurring")
            for _, item in self.jobs
            if item.pending_at(now)
        )
        if not gone:
            return self, recurring
        return replace(self, jobs=tuple(j for j in self.jobs if j not in gone)), True

    def _without(self, job_id: str) -> ScheduledWork:
        return replace(self, jobs=tuple(job for job in self.jobs if job[0] != job_id))

    def _without_wakeups(self) -> ScheduledWork:
        return replace(
            self, jobs=tuple(job for job in self.jobs if job[1].kind is not BackgroundKind.WAKEUP)
        )

    def _with(self, key: str, item: BackgroundItem) -> ScheduledWork:
        return replace(self, jobs=(*(job for job in self.jobs if job[0] != key), (key, item)))

    def _created(
        self,
        tool_use_id: str,
        tool_input: Mapping[str, object],
        content: str,
        result: Mapping[str, object],
        now: float,
        fire_fallback: float | None,
    ) -> ScheduledWork:
        job_id = result.get("id")
        if not isinstance(job_id, str):
            found = _CRON_ID.search(content)
            job_id = found.group(1) if found is not None else f"call:{tool_use_id}"
        recurring = tool_input.get("recurring", True) is not False
        fires = _seconds(result.get("nextFireAt"))
        if fires is None and not recurring:
            fires = fire_fallback
        until = (
            now + _cron_lifetime(content, result)
            if recurring or fires is None
            else fires + AFTER_DUE_MARGIN_SECONDS
        )
        item = _cron_item(
            tool_input,
            recurring=recurring,
            until=until,
            item_id=job_id,
            started_at=now,
            scheduled_at=None if recurring else fires,
        )
        return self._with(job_id, item)

    def _woken(
        self,
        tool_use_id: str,
        tool_input: Mapping[str, object],
        content: str,
        result: Mapping[str, object],
        now: float,
    ) -> ScheduledWork:
        due = _seconds(result.get("scheduledFor"))
        if due is None:
            delay = _WAKEUP_DELAY.search(content)
            wait = (
                float(delay.group(1))
                if delay is not None
                else _number(tool_input.get("delaySeconds"))
            )
            due = now + (wait or 0.0)
        prompt = tool_input.get("prompt")
        text = describe(prompt if isinstance(prompt, str) else "", limit=_PROMPT_LIMIT)
        wakeup_id = f"wakeup:{tool_use_id}"
        item = BackgroundItem(
            BackgroundKind.WAKEUP,
            f"wakeup with the prompt: {text}" if text else "wakeup",
            until=due + AFTER_DUE_MARGIN_SECONDS,
            item_id=wakeup_id,
            started_at=now,
            scheduled_at=due,
        )
        # A new wakeup takes the place of the pending one.
        return self._without_wakeups()._with(wakeup_id, item)

    def _listed(self, result: Mapping[str, object], now: float) -> ScheduledWork:
        listed = result.get("jobs")
        if not is_object_list(listed):
            return self
        known = dict(self.jobs)
        crons: list[tuple[str, BackgroundItem]] = []
        for entry in listed:
            if not is_object_dict(entry) or not isinstance(entry.get("id"), str):
                return self
            job_id = str(entry["id"])
            item = known.get(job_id) or _cron_item(
                entry,
                # A one-shot job is listed without the field.
                recurring=entry.get("recurring") is True,
                until=now + CRON_EXPIRY_SECONDS,
                item_id=job_id,
            )
            crons.append((job_id, item))
        others = tuple(job for job in self.jobs if job[1].kind is not BackgroundKind.CRON)
        return replace(self, jobs=(*others, *crons))


def _is_due(item: BackgroundItem, now: float) -> bool:
    one_shot = item.kind is BackgroundKind.WAKEUP or item.description.startswith("one-shot")
    return one_shot and item.until is not None and item.until - AFTER_DUE_MARGIN_SECONDS <= now


def _cron_item(
    fields: Mapping[str, object],
    *,
    recurring: bool,
    until: float,
    item_id: str | None = None,
    started_at: float | None = None,
    scheduled_at: float | None = None,
) -> BackgroundItem:
    prompt = fields.get("prompt")
    text = describe(prompt if isinstance(prompt, str) else "", limit=_PROMPT_LIMIT)
    shape = "recurring" if recurring else "one-shot"
    return BackgroundItem(
        BackgroundKind.CRON,
        f"{shape} cron `{fields.get('cron')}` with the prompt: {text}",
        until=until,
        item_id=item_id,
        started_at=started_at,
        scheduled_at=scheduled_at,
        cron_expr=_cron_expr(fields.get("cron")) if recurring else None,
    )


def _cron_lifetime(content: str, result: Mapping[str, object]) -> float:
    """How long a recurring job lives, as this CLI version states it."""
    stated = _seconds(result.get("maxAgeMs"))
    if stated is not None:
        return stated
    days = _CRON_LIFETIME.search(content)
    return CRON_EXPIRY_SECONDS if days is None else float(days.group(1)) * 24 * 3600.0


def _seconds(value: object) -> float | None:
    number = _number(value)
    return None if number is None else number / 1000.0


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _message_body(message: Mapping[str, object]) -> dict[str, object]:
    body = message.get("message")
    return body if is_object_dict(body) else {}
