from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from base.api_contracts.user_delivery import AgentStepsSnapshot, StepItem, StepItemIn, StepStatus


@dataclass(frozen=True, slots=True)
class AgentStep:
    title: str
    status: StepStatus
    blocked_reason: str | None
    status_changed_at: datetime

    def to_item(self) -> StepItem:
        return StepItem(
            title=self.title,
            status=self.status,
            blocked_reason=self.blocked_reason,
            status_changed_at=self.status_changed_at,
        )


@dataclass(frozen=True, slots=True)
class AgentSteps:
    steps: tuple[AgentStep, ...]
    updated_at: datetime | None

    @property
    def has_in_progress(self) -> bool:
        return any(step.status == "in_progress" for step in self.steps)

    @property
    def has_blocked(self) -> bool:
        return any(step.status == "blocked" for step in self.steps)

    @property
    def all_terminal(self) -> bool:
        return bool(self.steps) and all(step.status in {"done", "skipped"} for step in self.steps)

    def to_snapshot(self, *, max_visible_items: int = 6) -> AgentStepsSnapshot:
        return AgentStepsSnapshot(
            steps=[step.to_item() for step in self.steps],
            updated_at=self.updated_at,
            max_visible_items=max_visible_items,
        )


EMPTY_STEPS = AgentSteps(steps=(), updated_at=None)


def merge_step_timestamps(
    previous: Sequence[AgentStep],
    incoming: Sequence[StepItemIn],
    *,
    now: datetime,
) -> tuple[AgentStep, ...]:
    by_key: dict[tuple[str, StepStatus, str | None], deque[datetime]] = {}
    for step in previous:
        key = (step.title, step.status, step.blocked_reason)
        by_key.setdefault(key, deque()).append(step.status_changed_at)

    merged: list[AgentStep] = []
    for item in incoming:
        key = (item.title, item.status, item.blocked_reason)
        prior_times = by_key.get(key)
        changed_at = prior_times.popleft() if prior_times else now
        merged.append(
            AgentStep(
                title=item.title,
                status=item.status,
                blocked_reason=item.blocked_reason,
                status_changed_at=changed_at,
            )
        )
    return tuple(merged)
