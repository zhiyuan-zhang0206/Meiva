from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping

from base.api_contracts.harness.arp.events import ToolResult, ToolUse
from base.lm.harness.antigravity.background.collectors import BackgroundState
from base.lm.harness.antigravity.trajectory import DescendantSnapshot
from base.lm.harness.base_session import SessionClock
from base.lm.harness.session import BackgroundItem
from base.log import logger

type DescendantFetcher = Callable[
    [bool], Awaitable[DescendantSnapshot | tuple[Mapping[str, int], Collection[str]] | None]
]
type TaskSpawner = Callable[[Coroutine[object, object, None]], asyncio.Task[None]]

# meiva:link base/lm/harness/antigravity/docs/antigravity.md
_DESCENDANT_BACKOFF_CAP_MULTIPLIER = 6
_DESCENDANT_BACKOFF_MAX_SHIFT = 3


class BackgroundTracker:
    def __init__(
        self,
        state: BackgroundState,
        *,
        clock: SessionClock,
        child_label: Callable[[str], str | None],
        spawn: TaskSpawner | None = None,
        fetch_descendants: DescendantFetcher | None = None,
        descendant_refresh_interval: float = 5.0,
        can_refresh: Callable[[], bool] | None = None,
    ) -> None:
        self._state = state
        self._clock = clock
        self._child_label = child_label
        self._spawn = spawn
        self._fetch_descendants = fetch_descendants
        self._descendant_refresh_interval = descendant_refresh_interval
        self._can_refresh = can_refresh
        self._descendant_task: asyncio.Task[None] | None = None
        self._last_descendant_refresh: float | None = None
        self._unchanged_descendant_refreshes = 0
        self._verify_descendants = False
        self._changed = asyncio.Event()

    def _now(self) -> float:
        return self._clock.now().timestamp()

    def _mono(self) -> float:
        return self._clock.monotonic()

    def _updated(self) -> None:
        self._changed.set()

    def clear_wait(self) -> None:
        self._changed.clear()

    def signal(self) -> None:
        self._changed.set()

    async def wait(self) -> None:
        _ = await self._changed.wait()

    @property
    def has_detached(self) -> bool:
        return self._state.schedules.has_detached

    @property
    def timer_ids(self) -> frozenset[str]:
        return self._state.schedules.timer_ids

    @property
    def has_open_timer(self) -> bool:
        return self._state.schedules.has_open_timer

    @property
    def has_unbound_timer(self) -> bool:
        return self._state.schedules.has_unbound_timer

    @property
    def open_timer_tool_ids(self) -> frozenset[str]:
        return self._state.schedules.open_timer_tool_ids

    @property
    def open_timer_task_ids(self) -> frozenset[str]:
        return self._state.schedules.open_timer_task_ids

    def blocks_prompt(self, *, draining_echo: bool) -> bool:
        return self._state.schedules.blocks_prompt(self._now(), draining_echo=draining_echo)

    def reply_deadline(self) -> float | None:
        return self._state.schedules.reply_deadline(self._now())

    def note_reply_progress(self) -> None:
        # Extending a deadline never unblocks _await_background_reply(), so avoid signaling on
        # every streamed frame.
        self._state = self._state.note_reply_progress(now=self._now())

    def pending(self) -> tuple[BackgroundItem, ...]:
        return self._state.pending_at(self._now())

    def silence_floor_monotonic(self, turn_ids: Collection[str]) -> float | None:
        return self._state.schedules.silence_floor_monotonic(turn_ids)

    def release_silence_floor(self, turn_id: str) -> None:
        self._state = self._state.with_schedules(
            self._state.schedules.release_silence_floor(turn_id)
        )

    def on_assistant_text(self, turn_id: str) -> None:
        self._state = self._state.with_schedules(
            self._state.schedules.on_assistant_text(turn_id, monotonic_now=self._mono())
        )

    def on_input(self, turn_id: str, *, prior_timers: frozenset[str]) -> None:
        self._state = self._state.with_schedules(
            self._state.schedules.on_input(
                turn_id, monotonic_now=self._mono(), prior_timers=prior_timers
            )
        )

    def on_wakeup(self, turn_id: str) -> None:
        self._state = self._state.with_schedules(
            self._state.schedules.on_wakeup(turn_id, monotonic_now=self._mono())
        )

    def finish_turn(self, turn_id: str, *, cancelled: bool) -> None:
        now = self._now()
        self._state = self._state.with_schedules(
            self._state.schedules.finish_turn(
                turn_id, now=now, monotonic_now=self._mono(), cancelled=cancelled
            )
        )
        self._updated()

    def observe_tool(self, event: ToolUse | ToolResult, *, include_schedules: bool = True) -> None:
        now = self._now()
        before_subagents = self._state.subagents
        self._state, _sched_changed, changed = self._state.observe_tool(
            event,
            now=now,
            mono=self._mono(),
            child_label=self._child_label,
            include_schedules=include_schedules,
        )
        if changed:
            self._updated()
        if self._state.subagents is not before_subagents:
            self._unchanged_descendant_refreshes = 0
            self.maybe_refresh_descendants()

    def observe_launched_command(
        self, task_id: str, params: Mapping[str, object], content: str
    ) -> None:
        now = self._now()
        before = self._state
        self._state = before.observe_launched_command(task_id, params, content, now=now)
        if self._state is not before:
            self._updated()

    def observe_launched_schedule(
        self, task_id: str, params: Mapping[str, object], *, detached: bool = False
    ) -> bool:
        before = self._state
        self._state, matched = before.observe_launched_schedule(
            task_id, params, now=self._now(), detached=detached
        )
        if self._state is not before:
            self._updated()
        return matched

    def observe_completed_command(self, task_id: str) -> None:
        before = self._state
        self._state = before.observe_completed_command(task_id)
        if self._state is not before:
            self._updated()

    def observe_command_notice(self, sender: str, prompt: str) -> None:
        before = self._state
        self._state = before.observe_command_notice(sender, prompt, now=self._now())
        if self._state is not before:
            self._updated()

    def observe_notice(
        self,
        sender: str,
        prompt: str,
        *,
        row_index: int | None = None,
        timer_prompt: str | None = None,
    ) -> None:
        now = self._now()
        before_subagents = self._state.subagents
        self._state, _sched_changed, changed = self._state.observe_notice(
            sender, prompt, now=now, row_index=row_index, timer_prompt=timer_prompt
        )
        if changed:
            self._updated()
        if self._state.subagents is not before_subagents and any(
            entry.conversation_id == sender and not entry.active
            for entry in self._state.subagents.entries
        ):
            self._verify_descendants = True
            self._unchanged_descendant_refreshes = 0
            self.maybe_refresh_descendants()

    def reconcile_descendants(
        self,
        snapshot: DescendantSnapshot | Mapping[str, int],
        active_direct: Collection[str] = (),
    ) -> None:
        now = self._now()
        before = self._state
        self._state = before.reconcile_subagent_descendants(
            snapshot,
            active_direct,
            now=now,
            child_label=self._child_label,
        )
        if self._state is not before:
            self._unchanged_descendant_refreshes = 0
            self._updated()
        else:
            self._unchanged_descendant_refreshes = min(
                self._unchanged_descendant_refreshes + 1, _DESCENDANT_BACKOFF_MAX_SHIFT
            )

    def _descendant_interval(self) -> float:
        factor = min(
            1 << min(self._unchanged_descendant_refreshes, _DESCENDANT_BACKOFF_MAX_SHIFT),
            _DESCENDANT_BACKOFF_CAP_MULTIPLIER,
        )
        return self._descendant_refresh_interval * factor

    def maybe_refresh_descendants(self) -> None:
        if self._spawn is None or self._fetch_descendants is None:
            return
        if self._can_refresh is not None and not self._can_refresh():
            return
        # Keep refreshing even after tracked direct children clear/expire so spontaneously
        # woken descendants are observed while the language_server remains connected; unchanged
        # refreshes still back off exponentially via _descendant_interval().
        if self._descendant_task is not None and not self._descendant_task.done():
            return
        mono = self._mono()
        if (
            not self._verify_descendants
            and self._last_descendant_refresh is not None
            and (mono - self._last_descendant_refresh) < self._descendant_interval()
        ):
            return
        verify = self._verify_descendants
        self._verify_descendants = False
        self._last_descendant_refresh = mono
        self._descendant_task = self._spawn(
            self._run_descendant_refresh(self._fetch_descendants, force_fresh=verify)
        )

    async def _run_descendant_refresh(self, fetch: DescendantFetcher, *, force_fresh: bool) -> None:
        try:
            result = await fetch(force_fresh)
        except (OSError, RuntimeError, ValueError):
            return
        finally:
            if self._descendant_task is asyncio.current_task():
                self._descendant_task = None
        if result is None:
            return
        if isinstance(result, DescendantSnapshot):
            self.reconcile_descendants(result)
            return
        counts, active_direct = result
        self.reconcile_descendants(counts, active_direct)

    def cancel_refresh(self) -> None:
        self._verify_descendants = False
        self._unchanged_descendant_refreshes = 0
        task, self._descendant_task = self._descendant_task, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            _ = task.cancel()

    def tick(self, *, foreground_active: bool) -> int:
        now = self._now()
        self._state, expired, changed = self._state.tick(now)
        if changed:
            self._updated()
        self.maybe_refresh_descendants()
        if expired:
            logger.warning(
                "Expired agy ACP timer keepalive without a verified reply",
                event="agy_acp_timer_reply_expired",
                timer_count=expired,
                foreground_active=foreground_active,
            )
        return expired

    def retire(self) -> None:
        self.cancel_refresh()
        self._last_descendant_refresh = None
        self._unchanged_descendant_refreshes = 0
        self._state = self._state.cleared()
        self._changed.set()
