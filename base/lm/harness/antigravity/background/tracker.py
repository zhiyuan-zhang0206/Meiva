from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping

from base.lm.harness.antigravity.background.collectors import BackgroundState
from base.lm.harness.base_session import SessionClock
from base.lm.harness.events import ToolResult, ToolUse
from base.lm.harness.session import BackgroundItem


class BackgroundTracker:
    def __init__(
        self,
        state: BackgroundState,
        *,
        clock: SessionClock,
        persist: Callable[[tuple[BackgroundItem, ...]], None],
        invalidate_wait: Callable[[], None],
        child_label: Callable[[str], str | None],
    ) -> None:
        self._state = state
        self._clock = clock
        self._persist = persist
        self._invalidate_wait = invalidate_wait
        self._child_label = child_label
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
        self._state, sched_changed, changed = self._state.observe_tool(
            event,
            now=now,
            mono=self._mono(),
            child_label=self._child_label,
            include_schedules=include_schedules,
        )
        if changed:
            self._updated(now, invalidate_wait=sched_changed)

    def observe_launched_command(
        self, task_id: str, params: Mapping[str, object], content: str
    ) -> None:
        now = self._now()
        before = self._state
        self._state = before.observe_launched_command(task_id, params, content, now=now)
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
        self._state, sched_changed, changed = self._state.observe_notice(
            sender, prompt, now=now, row_index=row_index, timer_prompt=timer_prompt
        )
        if changed:
            self._updated(now, invalidate_wait=sched_changed)

    def tick(self) -> int:
        now = self._now()
        self._state, expired, changed = self._state.tick(now)
        if changed:
            self._updated(now, invalidate_wait=expired > 0)
        return expired

    def retire(self) -> tuple[BackgroundItem, ...]:
        lost = self._state.pending_at(self._now())
        self._state = self._state.cleared()
        self._changed.set()
        return lost
