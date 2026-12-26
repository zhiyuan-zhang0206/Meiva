from __future__ import annotations

import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace

from base.api_contracts.harness.arp.events import ToolResult, ToolUse
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.wire.acp import PlannerRowCodec
from base.lm.harness.session import BackgroundItem, BackgroundKind, describe

# meiva:link base/lm/harness/antigravity/docs/antigravity.md
SCHEDULE_TOOL = "schedule"
MANAGE_TASK_TOOL = "manage_task"
UNBOUNDED_SCHEDULE_SECONDS = 24 * 3600.0
BACKGROUND_REPLY_SECONDS = 30.0
_LIMIT = 100
_CLOSED_REMEMBERED = 256
_TASK_ID_RE = re.compile(r"task id:\s*([^\s\"']+)", re.IGNORECASE)
_TASK_CANCELLED_RE = re.compile(r'Task\s+"([^"]+)"\s+cancelled\.', re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ActiveTimer:
    turn_id: str
    tool_use_id: str
    due_monotonic: float
    conditional: bool = False
    task_id: str | None = None
    armed: bool = False
    waited: bool = False
    extends_silence: bool = True


@dataclass(frozen=True, slots=True)
class _PendingKill:
    tool_use_id: str
    turn_id: str
    task_id: str | None


@dataclass(frozen=True, slots=True)
class _DetachedTimer:
    tool_id: str
    due: float
    work: BackgroundItem
    prompt: str
    task_id: str | None


@dataclass(frozen=True, slots=True)
class Schedules:
    calls: tuple[tuple[str, Mapping[str, object]], ...] = ()
    items: tuple[BackgroundItem, ...] = ()
    timers: tuple[ActiveTimer, ...] = ()
    background_timers: tuple[_DetachedTimer, ...] = ()
    replies: tuple[_DetachedTimer, ...] = ()
    reply_wait_seconds: float = BACKGROUND_REPLY_SECONDS
    pending_kills: tuple[_PendingKill, ...] = ()
    max_timer_seconds: float = UNBOUNDED_SCHEDULE_SECONDS
    expired_replies: tuple[tuple[str, str | None], ...] = ()
    closed_task_ids: tuple[str, ...] = ()

    def cleared(self) -> Schedules:
        return Schedules(
            max_timer_seconds=self.max_timer_seconds, reply_wait_seconds=self.reply_wait_seconds
        )

    def observe_tool(self, event: ToolUse | ToolResult, *, now: float, mono: float) -> Schedules:
        if isinstance(event, ToolUse):
            return self.tool_used(
                event.tool_use_id,
                event.name,
                event.tool_input,
                turn_id=event.turn_id,
                monotonic_now=mono,
            )
        return self.tool_returned(
            event.tool_use_id,
            is_error=event.is_error,
            now=now,
            content=event.content,
            monotonic_now=mono,
        )

    def tool_used(
        self,
        tool_use_id: str,
        name: str,
        params: Mapping[str, object],
        *,
        turn_id: str = "",
        monotonic_now: float | None = None,
    ) -> Schedules:
        if name == SCHEDULE_TOOL:
            timers = self.timers
            if monotonic_now is not None and (wait := _duration(params)) is not None:
                capped = min(wait, self.max_timer_seconds)
                timers = (
                    *timers,
                    ActiveTimer(
                        turn_id=turn_id,
                        tool_use_id=tool_use_id,
                        due_monotonic=monotonic_now + capped,
                        conditional=_is_conditional(params),
                    ),
                )
            return replace(self, calls=(*self.calls, (tool_use_id, params)), timers=timers)
        if name == MANAGE_TASK_TOOL and _is_kill_action(params):
            kill = _PendingKill(
                tool_use_id=tool_use_id,
                turn_id=turn_id,
                task_id=_task_id_param(params),
            )
            return replace(self, pending_kills=(*self.pending_kills, kill))
        if monotonic_now is None or not self.timers:
            return self
        return self._prune_on_activity(
            turn_id, monotonic_now=monotonic_now, drop_armed_conditional=True
        )

    def tool_returned(
        self,
        tool_use_id: str,
        *,
        is_error: bool,
        now: float,
        content: str = "",
        monotonic_now: float | None = None,
    ) -> Schedules:
        kill = next(
            (entry for entry in self.pending_kills if entry.tool_use_id == tool_use_id), None
        )
        if kill is not None:
            return self._finish_kill(kill, is_error=is_error, content=content)
        calls = dict(self.calls)
        params = calls.pop(tool_use_id, None)
        task_id = _extract_task_id(content)
        if params is None:
            return self._return_untracked_call(
                tool_use_id, now=now, is_error=is_error, task_id=task_id
            )
        remaining = self._finish_detached(tool_use_id, now=now, is_error=is_error, task_id=task_id)
        remaining = replace(remaining, calls=tuple(calls.items()))
        if is_error:
            return replace(
                remaining, timers=tuple(t for t in self.timers if t.tool_use_id != tool_use_id)
            )
        if _duration(params) is not None:
            timers = _arm_timer(
                self.timers,
                tool_use_id=tool_use_id,
                task_id=task_id,
                monotonic_now=monotonic_now,
            )
            # Keep params for async timers (returned with a task_id) so finish_turn can detach
            # them into background_timers; blocking timers without task_id drop params on return.
            if task_id is not None and any(t.tool_use_id == tool_use_id for t in timers):
                calls[tool_use_id] = params
                remaining = replace(remaining, calls=tuple(calls.items()))
            return replace(remaining, timers=timers)
        until = now + self.max_timer_seconds
        item = BackgroundItem(
            BackgroundKind.SCHEDULE,
            _schedule_label(params),
            until=until,
            item_id=task_id or tool_use_id,
        )
        return replace(remaining, items=(*self.items, item))

    def _return_untracked_call(
        self, tool_use_id: str, *, now: float, is_error: bool, task_id: str | None
    ) -> Schedules:
        if any(timer.tool_id == tool_use_id for timer in self.background_timers):
            return self._finish_detached(tool_use_id, now=now, is_error=is_error, task_id=task_id)
        return self

    def _finish_detached(
        self, tool_id: str, *, now: float, is_error: bool, task_id: str | None
    ) -> Schedules:
        pending = tuple(timer for timer in self.background_timers if timer.tool_id != tool_id)
        if is_error or len(pending) == len(self.background_timers):
            return replace(self, background_timers=pending)
        replies = (
            replace(
                timer,
                work=replace(
                    timer.work,
                    until=now + self.reply_wait_seconds,
                    item_id=task_id or timer.work.item_id,
                ),
                task_id=task_id or timer.task_id,
            )
            for timer in self.background_timers
            if timer.tool_id == tool_id
        )
        return replace(self, background_timers=pending, replies=(*self.replies, *replies))

    def on_assistant_text(self, turn_id: str, *, monotonic_now: float) -> Schedules:
        if not self.timers:
            return self
        updated: list[ActiveTimer] = []
        for timer in self.timers:
            if timer.turn_id != turn_id:
                updated.append(timer)
                continue
            if timer.armed and monotonic_now >= timer.due_monotonic:
                continue
            if timer.armed and timer.conditional and timer.waited:
                continue
            updated.append(replace(timer, waited=True) if timer.armed else timer)
        return replace(self, timers=tuple(updated))

    @property
    def timer_ids(self) -> frozenset[str]:
        return frozenset(timer.tool_use_id for timer in self.timers)

    @property
    def has_open_timer(self) -> bool:
        return bool(self.timers or self.background_timers)

    @property
    def has_unbound_timer(self) -> bool:
        return any(timer.task_id is None for timer in self.timers)

    @property
    def open_timer_tool_ids(self) -> frozenset[str]:
        return frozenset(timer.tool_use_id for timer in self.timers) | frozenset(
            timer.tool_id for timer in self.background_timers
        )

    @property
    def open_timer_task_ids(self) -> frozenset[str]:
        return frozenset(
            timer.task_id for timer in self.timers if timer.task_id is not None
        ) | frozenset(
            timer.task_id for timer in self.background_timers if timer.task_id is not None
        )

    def bind_task_id(self, task_id: str, params: Mapping[str, object]) -> tuple[Schedules, bool]:
        if not task_id:
            return self, False
        if self._knows_task_id(task_id):
            return self, True
        target = _timer_key(params)
        if target is None:
            return self, False
        calls = dict(self.calls)
        for index, timer in enumerate(self.timers):
            if timer.task_id is not None:
                continue
            call_params = calls.get(timer.tool_use_id)
            if call_params is not None and _timer_key(call_params) == target:
                updated = (
                    *self.timers[:index],
                    replace(timer, task_id=task_id),
                    *self.timers[index + 1 :],
                )
                return replace(self, timers=updated), True
        return self, False

    def register_detached_schedule(
        self, task_id: str, params: Mapping[str, object], *, now: float
    ) -> tuple[Schedules, bool]:
        if not task_id:
            return self, False
        if self._knows_task_id(task_id):
            return self, True
        wait = _duration(params)
        if wait is not None:
            capped = min(wait, self.max_timer_seconds)
            due = now + capped
            work = BackgroundItem(
                BackgroundKind.SCHEDULE,
                _schedule_label(params),
                until=due + self.reply_wait_seconds,
                scheduled_at=due,
                item_id=task_id,
            )
            detached = _DetachedTimer(task_id, due, work, _param_prompt(params), task_id)
            return replace(self, background_timers=(*self.background_timers, detached)), True
        item = BackgroundItem(
            BackgroundKind.SCHEDULE,
            _schedule_label(params),
            until=now + self.max_timer_seconds,
            item_id=task_id,
        )
        return replace(self, items=(*self.items, item)), True

    def _knows_task_id(self, task_id: str) -> bool:
        return (
            task_id in self.closed_task_ids
            or any(
                timer.task_id == task_id
                for timer in (*self.timers, *self.background_timers, *self.replies)
            )
            or any(item.item_id == task_id for item in self.items)
            or any(expired_task_id == task_id for _, expired_task_id in self.expired_replies)
        )

    def on_input(
        self, turn_id: str, *, monotonic_now: float, prior_timers: frozenset[str] | None = None
    ) -> Schedules:
        return self._prune_on_activity(
            turn_id, monotonic_now=monotonic_now, drop_any_conditional=True, eligible=prior_timers
        )

    def on_wakeup(self, turn_id: str, *, monotonic_now: float) -> Schedules:
        return self._prune_on_activity(
            turn_id, monotonic_now=monotonic_now, drop_any_conditional=True
        )

    def finish_turn(
        self, turn_id: str, *, now: float, monotonic_now: float, cancelled: bool = False
    ) -> Schedules:
        calls = dict(self.calls)
        current = tuple(t for t in self.timers if t.turn_id == turn_id)
        detached = (
            ()
            if cancelled
            else tuple(
                self._detach(
                    timer, calls[timer.tool_use_id], due=now + timer.due_monotonic - monotonic_now
                )
                for timer in current
                if timer.tool_use_id in calls
            )
        )
        detached_ids = {timer.tool_id for timer in detached}
        return replace(
            self,
            calls=_drop_calls(self.calls, detached_ids),
            timers=tuple(t for t in self.timers if t.turn_id != turn_id),
            background_timers=(*self.background_timers, *detached),
            pending_kills=tuple(k for k in self.pending_kills if k.turn_id != turn_id),
        )

    def _detach(
        self, timer: ActiveTimer, params: Mapping[str, object], *, due: float
    ) -> _DetachedTimer:
        work = BackgroundItem(
            BackgroundKind.SCHEDULE,
            _schedule_label(params),
            until=due + self.reply_wait_seconds,
            scheduled_at=due,
            item_id=timer.task_id or timer.tool_use_id,
        )
        return _DetachedTimer(
            timer.tool_use_id,
            due,
            work,
            _param_prompt(params),
            timer.task_id,
        )

    @property
    def has_detached(self) -> bool:
        return bool(self.background_timers or self.replies)

    def reply_deadline(self, now: float) -> float | None:
        due = tuple(timer.work.until for timer in self.background_timers if timer.due <= now)
        deadlines = (*due, *(reply.work.until for reply in self.replies))
        return min((end for end in deadlines if end is not None), default=None)

    def note_reply_progress(self, now: float) -> Schedules:
        """Extend silence deadlines for due or returned detached timers on observed progress."""
        if not self.has_detached:
            return self
        deadline = now + self.reply_wait_seconds
        background_timers, bg_changed = _extend_detached(
            self.background_timers, deadline=deadline, due_by=now
        )
        replies, reply_changed = _extend_detached(self.replies, deadline=deadline)
        if not bg_changed and not reply_changed:
            return self
        return replace(self, background_timers=background_timers, replies=replies)

    def blocks_prompt(self, now: float, *, draining_echo: bool) -> bool:
        return self.reply_deadline(now) is not None or (
            draining_echo and bool(self.pending_at(now))
        )

    def expire_replies(self, now: float) -> tuple[Schedules, int]:
        expired = tuple(
            timer
            for timer in (*self.background_timers, *self.replies)
            if not timer.work.pending_at(now)
        )
        if not expired:
            return self, 0
        remaining = self._remove_detached({timer.tool_id for timer in expired})
        identities = (*self.expired_replies, *((timer.prompt, timer.task_id) for timer in expired))
        return replace(remaining, expired_replies=identities), len(expired)

    def reply_finished(self, sender: str, prompt: str | None, *, now: float) -> Schedules:
        if prompt is None:
            return self
        pending = (*self.replies, *self.background_timers)
        for timer in pending:
            if timer.task_id == sender:
                return replace(
                    self._remove_detached({timer.tool_id}),
                    closed_task_ids=self._remember_closed(sender),
                )
        if (cleared := self._clear_armed_timer(sender)) is not None:
            return cleared
        if (seen := self._consume_expired_reply(sender, prompt, pending, now=now)) is not None:
            return seen
        candidates = tuple(
            timer
            for timer in pending
            if timer.task_id is None
            and timer.prompt == prompt
            and (timer in self.replies or timer.due <= now)
        )
        if len(candidates) != 1:
            return self
        matched = candidates[0]
        return replace(
            self._remove_detached({matched.tool_id}),
            closed_task_ids=self._remember_closed(matched.task_id or sender),
        )

    def _clear_armed_timer(self, sender: str) -> Schedules | None:
        cleared_ids = {timer.tool_use_id for timer in self.timers if timer.task_id == sender}
        if not cleared_ids:
            return None
        return replace(
            self,
            calls=_drop_calls(self.calls, cleared_ids),
            timers=tuple(t for t in self.timers if t.tool_use_id not in cleared_ids),
            closed_task_ids=self._remember_closed(sender),
        )

    def _consume_expired_reply(
        self, sender: str, prompt: str, pending: tuple[_DetachedTimer, ...], *, now: float
    ) -> Schedules | None:
        for index, (_, task_id) in enumerate(self.expired_replies):
            if task_id == sender:
                return replace(
                    self._forget_expiration(index),
                    closed_task_ids=self._remember_closed(sender),
                )
        key = (prompt, None)
        if key not in self.expired_replies:
            return None
        if any(
            timer.prompt == prompt
            and timer.task_id is None
            and (timer in self.replies or timer.due <= now)
            for timer in pending
        ):
            return self
        return replace(
            self._forget_expiration(self.expired_replies.index(key)),
            closed_task_ids=self._remember_closed(sender),
        )

    def _forget_expiration(self, index: int) -> Schedules:
        return replace(
            self,
            expired_replies=(*self.expired_replies[:index], *self.expired_replies[index + 1 :]),
        )

    def _remove_detached(self, tool_ids: set[str]) -> Schedules:
        return replace(
            self,
            calls=tuple(call for call in self.calls if call[0] not in tool_ids),
            background_timers=tuple(
                timer for timer in self.background_timers if timer.tool_id not in tool_ids
            ),
            replies=tuple(timer for timer in self.replies if timer.tool_id not in tool_ids),
        )

    def release_silence_floor(self, turn_id: str) -> Schedules:
        return replace(
            self,
            timers=tuple(
                replace(timer, extends_silence=False) if timer.turn_id == turn_id else timer
                for timer in self.timers
            ),
        )

    def silence_floor_monotonic(self, turn_ids: Collection[str]) -> float | None:
        if not turn_ids or not self.timers:
            return None
        floors: list[float] = []
        for turn_id in turn_ids:
            turn_timers = [
                t.due_monotonic for t in self.timers if t.turn_id == turn_id and t.extends_silence
            ]
            if not turn_timers:
                return None
            floors.append(max(turn_timers))
        return min(floors)

    def pending_at(self, now: float) -> tuple[BackgroundItem, ...]:
        items = (*self.items, *(timer.work for timer in (*self.replies, *self.background_timers)))
        return tuple(item for item in items if item.pending_at(now))

    def _finish_kill(self, kill: _PendingKill, *, is_error: bool, content: str = "") -> Schedules:
        rest_kills = tuple(k for k in self.pending_kills if k.tool_use_id != kill.tool_use_id)
        if is_error:
            return replace(self, pending_kills=rest_kills)
        task_id = kill.task_id or _extract_cancelled_task(content)
        resolved = replace(kill, task_id=task_id) if task_id != kill.task_id else kill
        killed_ids = {t.tool_use_id for t in self.timers if _kill_matches(t, resolved)}
        closed = self._remember_closed(task_id) if task_id else self.closed_task_ids
        return replace(
            self,
            calls=_drop_calls(self.calls, killed_ids),
            pending_kills=rest_kills,
            timers=tuple(t for t in self.timers if t.tool_use_id not in killed_ids),
            items=_without_item_id(self.items, task_id),
            background_timers=_without_task_id(self.background_timers, task_id),
            replies=_without_task_id(self.replies, task_id),
            closed_task_ids=closed,
        )

    def _remember_closed(self, task_id: str) -> tuple[str, ...]:
        if not task_id:
            return self.closed_task_ids
        rest = tuple(tid for tid in self.closed_task_ids if tid != task_id)
        return (*rest, task_id)[-_CLOSED_REMEMBERED:]

    def _prune_on_activity(
        self,
        turn_id: str,
        *,
        monotonic_now: float,
        drop_armed_conditional: bool = False,
        drop_any_conditional: bool = False,
        eligible: frozenset[str] | None = None,
    ) -> Schedules:
        if not self.timers:
            return self
        kept: list[ActiveTimer] = []
        for timer in self.timers:
            if timer.turn_id != turn_id or (
                eligible is not None and timer.tool_use_id not in eligible
            ):
                kept.append(timer)
                continue
            if timer.armed and monotonic_now >= timer.due_monotonic:
                continue
            if timer.conditional and (
                drop_any_conditional or (drop_armed_conditional and timer.armed)
            ):
                continue
            kept.append(timer)
        if len(kept) == len(self.timers):
            return self
        return replace(self, timers=tuple(kept))


def _schedule_label(params: Mapping[str, object]) -> str:
    label = describe(json.dumps(dict(params), sort_keys=True, default=str), limit=_LIMIT)
    return f"schedule {label}"


def _arm_timer(
    timers: tuple[ActiveTimer, ...],
    *,
    tool_use_id: str,
    task_id: str | None,
    monotonic_now: float | None,
) -> tuple[ActiveTimer, ...]:
    updated: list[ActiveTimer] = []
    for timer in timers:
        if timer.tool_use_id != tool_use_id:
            updated.append(timer)
            continue
        if monotonic_now is not None and monotonic_now >= timer.due_monotonic:
            continue
        updated.append(replace(timer, armed=True, task_id=task_id))
    return tuple(updated)


def _kill_matches(timer: ActiveTimer, kill: _PendingKill) -> bool:
    if kill.task_id is not None and timer.task_id is not None:
        return timer.task_id == kill.task_id
    return (
        bool(kill.turn_id)
        and timer.turn_id == kill.turn_id
        and (kill.task_id is None or timer.task_id is None)
    )


def _duration(params: Mapping[str, object]) -> float | None:
    for key, value in params.items():
        if key.lower() != "durationseconds":
            continue
        if isinstance(value, bool):
            return None
        parsed: float | None = None
        if isinstance(value, int | float):
            parsed = float(value)
        elif isinstance(value, str):
            stripped = value.strip()
            if stripped:
                try:
                    parsed = float(stripped)
                except ValueError:
                    return None
        if parsed is not None and math.isfinite(parsed) and parsed > 0:
            return parsed
        return None
    return None


def _is_conditional(params: Mapping[str, object]) -> bool:
    for key, value in params.items():
        if key.lower() != "timercondition":
            continue
        if isinstance(value, str):
            normalized = value.strip().lower()
            return bool(normalized) and normalized != "never"
        return value is not None
    return False


def _is_kill_action(params: Mapping[str, object]) -> bool:
    return _param_str(params, "action").lower() == "kill"


def _task_id_param(params: Mapping[str, object]) -> str | None:
    value = _param_str(params, "taskid")
    return value or None


def _param_str(params: Mapping[str, object], lower_name: str) -> str:
    for key, value in params.items():
        if key.lower() != lower_name or not isinstance(value, str):
            continue
        stripped = value.strip()
        if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
            try:
                decoded = object_of(json.loads, stripped)
            except ValueError:
                return stripped
            if isinstance(decoded, str):
                return decoded.strip()
        return stripped
    return ""


def _extract_cancelled_task(content: str) -> str | None:
    match = _TASK_CANCELLED_RE.search(content)
    return match.group(1) if match else None


def _drop_calls(
    calls: tuple[tuple[str, Mapping[str, object]], ...], drop_ids: set[str]
) -> tuple[tuple[str, Mapping[str, object]], ...]:
    return tuple((tid, p) for tid, p in calls if tid not in drop_ids) if drop_ids else calls


def _extend_detached(
    timers: tuple[_DetachedTimer, ...], *, deadline: float, due_by: float | None = None
) -> tuple[tuple[_DetachedTimer, ...], bool]:
    changed = False
    updated: list[_DetachedTimer] = []
    for timer in timers:
        eligible = due_by is None or timer.due <= due_by
        if eligible and timer.work.until is not None and timer.work.until < deadline:
            updated.append(replace(timer, work=replace(timer.work, until=deadline)))
            changed = True
        else:
            updated.append(timer)
    return (tuple(updated), True) if changed else (timers, False)


def _without_item_id(
    items: tuple[BackgroundItem, ...], task_id: str | None
) -> tuple[BackgroundItem, ...]:
    return items if task_id is None else tuple(item for item in items if item.item_id != task_id)


def _without_task_id(
    timers: tuple[_DetachedTimer, ...], task_id: str | None
) -> tuple[_DetachedTimer, ...]:
    return timers if task_id is None else tuple(t for t in timers if t.task_id != task_id)


def _extract_task_id(content: str) -> str | None:
    match = _TASK_ID_RE.search(content)
    return match.group(1) if match else None


def _param_prompt(params: Mapping[str, object]) -> str:
    return _param_str(params, "prompt")


def _timer_key(params: Mapping[str, object]) -> tuple[float, str, bool] | None:
    duration = _duration(params)
    if duration is None:
        return None
    return duration, _param_prompt(params), _is_conditional(params)


def _parent_call(
    planner: Mapping[str, object], result: Mapping[str, object]
) -> Mapping[str, object] | None:
    calls = planner.get("tool_calls")
    start, end = planner.get("step_index"), result.get("step_index")
    if type(start) is not int or type(end) is not int or not is_object_list(calls):
        return None
    offset = end - start - 1
    if not 0 <= offset < len(calls):
        return None
    call = calls[offset]
    return call if is_object_dict(call) else None


def parent_schedule_tasks(
    rows: Sequence[Mapping[str, object]],
) -> list[tuple[str, int, Mapping[str, object], str]]:
    """Return `(task_id, step_index, args, content)` for each running `schedule` launch row."""
    found: list[tuple[str, int, Mapping[str, object], str]] = []
    planner: Mapping[str, object] | None = None
    for row in rows:
        kind = row.get("type")
        if kind == "PLANNER_RESPONSE":
            planner = row
            continue
        if kind != "GENERIC" or planner is None:
            continue
        task = PlannerRowCodec.launched_command(dict(row))
        step = row.get("step_index")
        if task is None or type(step) is not int:
            continue
        call = _parent_call(planner, row)
        if call is None or call.get("name") != SCHEDULE_TOOL:
            continue
        args = call.get("args")
        content = row.get("content")
        found.append(
            (
                task,
                step,
                dict(args) if is_object_dict(args) else {},
                content if isinstance(content, str) else "",
            )
        )
    return found
