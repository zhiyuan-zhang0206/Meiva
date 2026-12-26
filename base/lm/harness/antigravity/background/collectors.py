from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace

from base.api_contracts.harness.arp.events import ToolResult, ToolUse
from base.lm.harness.antigravity.background.commands import (
    BACKGROUND_COMMAND_TTL_SECONDS,
    DAEMON_COMMAND_TTL_SECONDS,
    BackgroundCommands,
)
from base.lm.harness.antigravity.background.schedules import (
    BACKGROUND_REPLY_SECONDS,
    UNBOUNDED_SCHEDULE_SECONDS,
    Schedules,
)
from base.lm.harness.antigravity.background.subagents import (
    SUBAGENT_SILENCE_SECONDS,
    BackgroundSubagents,
)
from base.lm.harness.antigravity.trajectory import DescendantSnapshot
from base.lm.harness.session import BackgroundItem

_SEEN_NOTICES_LIMIT = 256


@dataclass(frozen=True, slots=True)
class BackgroundState:
    schedules: Schedules = field(default_factory=Schedules)
    commands: BackgroundCommands = field(default_factory=BackgroundCommands)
    subagents: BackgroundSubagents = field(default_factory=BackgroundSubagents)
    seen_notice_rows: tuple[int, ...] = ()

    @classmethod
    def configured(
        cls,
        *,
        max_timer_seconds: float = UNBOUNDED_SCHEDULE_SECONDS,
        reply_wait_seconds: float = BACKGROUND_REPLY_SECONDS,
        subagent_silence_seconds: float = SUBAGENT_SILENCE_SECONDS,
        command_ttl_seconds: float = BACKGROUND_COMMAND_TTL_SECONDS,
        daemon_ttl_seconds: float = DAEMON_COMMAND_TTL_SECONDS,
    ) -> BackgroundState:
        return cls(
            schedules=Schedules(
                max_timer_seconds=max_timer_seconds,
                reply_wait_seconds=reply_wait_seconds,
            ),
            commands=BackgroundCommands(
                command_ttl_seconds=command_ttl_seconds,
                daemon_ttl_seconds=daemon_ttl_seconds,
            ),
            subagents=BackgroundSubagents(silence_seconds=subagent_silence_seconds),
        )

    def cleared(self) -> BackgroundState:
        return BackgroundState(
            schedules=self.schedules.cleared(),
            commands=self.commands.cleared(),
            subagents=self.subagents.cleared(),
        )

    def with_schedules(self, schedules: Schedules) -> BackgroundState:
        return self if schedules is self.schedules else replace(self, schedules=schedules)

    def note_reply_progress(self, *, now: float) -> BackgroundState:
        schedules = self.schedules.note_reply_progress(now)
        return self if schedules is self.schedules else replace(self, schedules=schedules)

    def observe_tool(
        self,
        event: ToolUse | ToolResult,
        *,
        now: float,
        mono: float,
        child_label: Callable[[str], str | None] | None = None,
        include_schedules: bool = True,
    ) -> tuple[BackgroundState, bool, bool]:
        schedules = (
            self.schedules.observe_tool(event, now=now, mono=mono)
            if include_schedules
            else self.schedules
        )
        commands = self.commands.observe_tool(event, now=now)
        subagents = self.subagents.observe_tool(event, now=now, child_label=child_label)
        sched_changed = schedules is not self.schedules
        work_changed = (
            sched_changed or commands is not self.commands or subagents is not self.subagents
        )
        if not work_changed:
            return self, False, False
        return (
            replace(self, schedules=schedules, commands=commands, subagents=subagents),
            sched_changed,
            True,
        )

    def observe_launched_command(
        self, task_id: str, params: Mapping[str, object], content: str, *, now: float
    ) -> BackgroundState:
        commands = self.commands.observe_launched(task_id, params, content, now=now)
        return self if commands is self.commands else replace(self, commands=commands)

    def observe_launched_schedule(
        self,
        task_id: str,
        params: Mapping[str, object],
        *,
        now: float | None = None,
        detached: bool = False,
    ) -> tuple[BackgroundState, bool]:
        if detached:
            if now is None:
                raise ValueError("now is required when registering a detached schedule")
            schedules, matched = self.schedules.register_detached_schedule(task_id, params, now=now)
        else:
            schedules, matched = self.schedules.bind_task_id(task_id, params)
        return (
            self if schedules is self.schedules else replace(self, schedules=schedules)
        ), matched

    def observe_completed_command(self, task_id: str) -> BackgroundState:
        commands = self.commands.close_task(task_id)
        return self if commands is self.commands else replace(self, commands=commands)

    def observe_command_notice(self, sender: str, prompt: str, *, now: float) -> BackgroundState:
        commands = self.commands.observe_notice(sender, prompt, now=now)
        return self if commands is self.commands else replace(self, commands=commands)

    def reconcile_subagent_descendants(
        self,
        snapshot: DescendantSnapshot | Mapping[str, int],
        active_direct: Collection[str] = (),
        *,
        now: float,
        child_label: Callable[[str], str | None] | None = None,
    ) -> BackgroundState:
        subagents = self.subagents.reconcile_descendants(
            snapshot,
            active_direct,
            now=now,
            child_label=child_label,
        )
        return self if subagents is self.subagents else replace(self, subagents=subagents)

    def observe_notice(
        self,
        sender: str,
        prompt: str,
        *,
        now: float,
        row_index: int | None = None,
        timer_prompt: str | None = None,
    ) -> tuple[BackgroundState, bool, bool]:
        schedules = (
            self.schedules.reply_finished(sender, timer_prompt, now=now)
            if timer_prompt is not None
            else self.schedules
        )
        seen = self.seen_notice_rows
        commands, subagents = self.commands, self.subagents
        if row_index is None or row_index not in seen:
            if row_index is not None:
                seen = (*seen, row_index)[-_SEEN_NOTICES_LIMIT:]
            commands = self.commands.observe_notice(sender, prompt, now=now)
            subagents = self.subagents.observe_notice(sender, now=now)
        sched_changed = schedules is not self.schedules
        work_changed = (
            sched_changed or commands is not self.commands or subagents is not self.subagents
        )
        if not work_changed and seen is self.seen_notice_rows:
            return self, False, False
        return (
            replace(
                self,
                schedules=schedules,
                commands=commands,
                subagents=subagents,
                seen_notice_rows=seen,
            ),
            sched_changed,
            work_changed,
        )

    def tick(self, now: float) -> tuple[BackgroundState, int, bool]:
        commands = self.commands.prune(now)
        subagents = self.subagents.prune(now)
        schedules, expired = self.schedules.expire_replies(now)
        changed = (
            schedules is not self.schedules
            or commands is not self.commands
            or subagents is not self.subagents
        )
        if not changed:
            return self, 0, False
        return (
            replace(self, schedules=schedules, commands=commands, subagents=subagents),
            expired,
            True,
        )

    def pending_at(self, now: float) -> tuple[BackgroundItem, ...]:
        return (
            *self.schedules.pending_at(now),
            *self.subagents.pending_at(now),
            *self.commands.pending_at(now),
        )
