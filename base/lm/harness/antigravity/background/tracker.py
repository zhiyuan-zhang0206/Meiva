from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping

from base.lm.harness.antigravity.background.collectors import BackgroundState
from base.lm.harness.base_session import SessionClock
from base.lm.harness.events import ToolResult, ToolUse
from base.lm.harness.session import BackgroundItem
from base.log import logger

type DescendantFetcher = Callable[
    [bool], Awaitable[tuple[Mapping[str, int], Collection[str]] | None]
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
        persist: Callable[[tuple[BackgroundItem, ...]], None],
        invalidate_wait: Callable[[], None],
        child_label: Callable[[str], str | None],
        spawn: TaskSpawner | None = None,
        fetch_descendants: DescendantFetcher | None = None,
        descendant_refresh_interval: float = 5.0,
    ) -> None:
        self._state = state
        self._clock = clock
        self._persist = persist
        self._invalidate_wait = invalidate_wait
        self._child_label = child_label
        self._spawn = spawn
        self._fetch_descendants = fetch_descendants
        self._descendant_refresh_interval = descendant_refresh_interval
        self._descendant_task: asyncio.Task[None] | None = None
        self._last_descendant_refresh: float | None = None
        self._unchanged_descendant_refreshes = 0
        self._verify_descendants = False
        self._changed = asyncio.Event()

    def _now(self) -> float:
        return self._clock.now().timestamp()

    def _mono(self) -> float:
        return self._clock.monotonic()

    def _updated(self, now: float, *, invalidate_wait: bool = False) -> None:
        if invalidate_wait:
            self._invalidate_wait()
        self._persist(self._state.pending_at(now))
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

    def blocks_prompt(self, *, draining_echo: bool) -> bool:
        return self._state.schedules.blocks_prompt(self._now(), draining_echo=draining_echo)

    def reply_deadline(self) -> float | None:
        return self._state.schedules.reply_deadline(self._now())

    def pending(self) -> tuple[BackgroundItem, ...]:
        return self._state.pending_at(self._now())

    def silence_floor_monotonic(self, turn_ids: Collection[str]) -> float | None:
        return self._state.schedules.silence_floor_monotonic(turn_ids)

    def confirmed_wait_until(self, turn_id: str) -> float | None:
        return self._state.schedules.confirmed_wait_until(
            turn_id, now=self._now(), monotonic_now=self._mono()
        )

    def release_silence_floor(self, turn_id: str) -> None:
        self._state = self._state.with_schedules(
            self._state.schedules.release_silence_floor(turn_id)
        )

    def on_assistant_text(self, turn_id: str) -> None:
        self._invalidate_wait()
        self._state = self._state.with_schedules(
            self._state.schedules.on_assistant_text(turn_id, monotonic_now=self._mono())
        )

    def on_input(self, turn_id: str, *, prior_timers: frozenset[str]) -> None:
        self._invalidate_wait()
        self._state = self._state.with_schedules(
            self._state.schedules.on_input(
                turn_id, monotonic_now=self._mono(), prior_timers=prior_timers
            )
        )

    def on_wakeup(self, turn_id: str) -> None:
        self._state = self._state.with_schedules(
            self._state.schedules.on_wakeup(turn_id, monotonic_now=self._mono())
        )
        self._invalidate_wait()

    def finish_turn(self, turn_id: str, *, cancelled: bool) -> None:
        now = self._now()
        self._state = self._state.with_schedules(
            self._state.schedules.finish_turn(
                turn_id, now=now, monotonic_now=self._mono(), cancelled=cancelled
            )
        )
        self._updated(now, invalidate_wait=True)

    def observe_tool(self, event: ToolUse | ToolResult, *, include_schedules: bool = True) -> None:
        now = self._now()
        before_subagents = self._state.subagents
        self._state, sched_changed, changed = self._state.observe_tool(
            event,
            now=now,
            mono=self._mono(),
            child_label=self._child_label,
            include_schedules=include_schedules,
        )
        if changed:
            self._updated(now, invalidate_wait=sched_changed)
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
            self._updated(now)

    def observe_completed_command(self, task_id: str) -> None:
        now = self._now()
        before = self._state
        self._state = before.observe_completed_command(task_id)
        if self._state is not before:
            self._updated(now)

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
        self._state, sched_changed, changed = self._state.observe_notice(
            sender, prompt, now=now, row_index=row_index, timer_prompt=timer_prompt
        )
        if changed:
            self._updated(now, invalidate_wait=sched_changed)
        if self._state.subagents is not before_subagents and any(
            entry.conversation_id == sender and not entry.active
            for entry in self._state.subagents.entries
        ):
            self._verify_descendants = True
            self._unchanged_descendant_refreshes = 0
            self.maybe_refresh_descendants()

    def reconcile_descendants(
        self, counts: Mapping[str, int], active_direct: Collection[str] = ()
    ) -> None:
        now = self._now()
        before = self._state
        self._state = before.reconcile_subagent_descendants(counts, active_direct, now=now)
        if self._state is not before:
            self._unchanged_descendant_refreshes = 0
            self._updated(now)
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
        now = self._now()
        has_active = self._state.subagents.has_active(now)
        if not has_active and not self._verify_descendants:
            return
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
            self._updated(now, invalidate_wait=expired > 0)
        self.maybe_refresh_descendants()
        if expired:
            logger.warning(
                "Expired agy ACP timer keepalive without a verified reply",
                event="agy_acp_timer_reply_expired",
                timer_count=expired,
                foreground_active=foreground_active,
            )
        return expired

    def retire(self) -> tuple[BackgroundItem, ...]:
        self.cancel_refresh()
        self._last_descendant_refresh = None
        self._unchanged_descendant_refreshes = 0
        lost = self._state.pending_at(self._now())
        self._state = self._state.cleared()
        self._changed.set()
        return lost
