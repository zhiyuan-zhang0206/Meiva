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


@dataclass(frozen=True, slots=True)
class FocusSteerDecisionInput:
    is_running: bool
    display_to_user: bool
    is_external_harness: bool
    steps: AgentSteps
    now: datetime
    stale_seconds: float
    last_steered_at: datetime | None
    cooldown_seconds: float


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


def should_trigger_focus_steer(decision: FocusSteerDecisionInput) -> bool:
    if not (decision.is_running and decision.display_to_user and decision.is_external_harness):
        return False
    if (
        decision.last_steered_at is not None
        and (decision.now - decision.last_steered_at).total_seconds() < decision.cooldown_seconds
    ):
        return False
    if not decision.steps.steps:
        return True
    if decision.steps.all_terminal:
        return False
    if decision.steps.updated_at is None:
        return True
    return (decision.now - decision.steps.updated_at).total_seconds() >= decision.stale_seconds
