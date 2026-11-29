from __future__ import annotations

# meiva:link agent/graph/docs/skill-recall.md
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, JsonValue

from base.api_contracts.preparation import HookAttempt, HookCallPlan, HookState, HookUpdate
from base.host.env.agent_slices import SkillRecall
from base.lm.catalog.decide.types import YesNo

from .skill_questions import (
    PEER_GATE_WORK,
    STATE_PREAMBLE,
    RecallCandidate,
    candidate_batches,
    peer_gate_state,
    pick_skills,
    skill_note_text,
    skill_questions,
)


class SkillWindow(BaseModel):
    window: int = 0
    read: frozenset[str] = frozenset()
    prompted: frozenset[str] = frozenset()

    def for_compact(self, compact_version: int) -> SkillWindow:
        return SkillWindow(window=compact_version) if compact_version > self.window else self


@dataclass(frozen=True, slots=True)
class SkillRecallInput:
    settings: SkillRecall
    isolated: bool
    compact_expected: bool
    direct_inbound: bool
    peer_message: str | None
    has_assistant_reply: bool
    query: str
    max_questions: int | None
    candidates: tuple[RecallCandidate, ...]


class SkillRankPolicy(BaseModel):
    threshold: float
    limit: int
    exclude: frozenset[str]
    compact_version: int


class SkillRankBatch(SkillRankPolicy):
    candidates: tuple[RecallCandidate, ...]


def retained_candidates(
    candidates: Sequence[RecallCandidate],
    excluded: set[str] | frozenset[str],
) -> list[RecallCandidate]:
    return [candidate for candidate in candidates if candidate.identifier not in excluded]


def peer_gate_needed(*, has_recorded_skills: bool, has_assistant_reply: bool) -> bool:
    return has_recorded_skills or has_assistant_reply


def _questions_payload(questions: Mapping[str, YesNo]) -> list[JsonValue]:
    return [
        {
            "id": name,
            "question": value.question,
            "true_if": value.true_if,
            "false_if": value.false_if,
        }
        for name, value in questions.items()
    ]


def _peer_gate(
    attempt: HookAttempt,
    state: HookState,
    view: SkillRecallInput,
    text: str,
) -> HookCallPlan:
    settings = view.settings
    return HookCallPlan.of(
        attempt,
        state,
        phase="peer_gate",
        batch_id="0",
        fallback="allow_skill_ranking",
        inputs={
            "model": settings.skill_recall_model,
            "state": peer_gate_state(text, settings.skill_recall_peer_gate_max_chars),
            "questions": _questions_payload({"work": PEER_GATE_WORK}),
            "timeout": settings.skill_recall_peer_gate_deadline_seconds,
            "floor": settings.skill_recall_peer_gate_work_floor,
        },
    )


def _rank_plan(
    attempt: HookAttempt,
    state: HookState,
    view: SkillRecallInput,
    candidates: Sequence[RecallCandidate],
    excluded: frozenset[str],
    compact_version: int,
) -> tuple[HookCallPlan, ...]:
    settings = view.settings
    threshold = (
        settings.skill_recall_threshold
        if view.direct_inbound
        else settings.skill_recall_peer_threshold
    )
    return tuple(
        HookCallPlan.of(
            attempt,
            state,
            phase="rank",
            batch_id=str(number),
            fallback="skip_recall",
            inputs={
                "model": settings.skill_recall_model,
                "state": STATE_PREAMBLE + view.query,
                "questions": _questions_payload(skill_questions(batch)),
                "candidates": [list[JsonValue](candidate) for candidate in batch],
                "timeout": settings.skill_recall_deadline_seconds,
                "threshold": threshold,
                "limit": settings.skill_recall_max,
                "exclude": list[JsonValue](sorted(excluded)),
                "compact_version": compact_version,
            },
        )
        for number, batch in enumerate(candidate_batches(candidates, view.max_questions))
    )


def plan_skill_recall(
    attempt: HookAttempt,
    state: HookState,
    compact_version: int,
    view: SkillRecallInput,
    *,
    gate: Literal["pending", "passed", "skipped", "fallback"] = "pending",
) -> tuple[HookCallPlan, ...]:
    if not view.settings.skill_recall_enabled or view.isolated or view.compact_expected:
        return ()
    recorded = SkillWindow.model_validate(state.payload)
    window = recorded.for_compact(compact_version)
    excluded = window.read | window.prompted
    candidates = retained_candidates(view.candidates, excluded)
    if not candidates:
        return ()
    if not view.direct_inbound:
        if not view.settings.skill_recall_peer_messages or view.peer_message is None:
            return ()
        if peer_gate_needed(
            has_recorded_skills=bool(recorded.read or recorded.prompted),
            has_assistant_reply=view.has_assistant_reply,
        ):
            if not view.peer_message.strip() or gate == "skipped":
                return ()
            if gate == "pending":
                return (_peer_gate(attempt, state, view, view.peer_message),)
    return (
        _rank_plan(attempt, state, view, candidates, excluded, compact_version)
        if view.query
        else ()
    )


def prepare_skill_result(
    state: HookState,
    compact_version: int,
    plans: tuple[HookCallPlan, ...],
    scores: Mapping[str, float] | None,
) -> HookUpdate:
    recorded = SkillWindow.model_validate(state.payload)
    window = recorded.for_compact(compact_version)
    picked, candidates = _settled_ranks(
        state, compact_version, window.read | window.prompted, plans, scores or {}
    )
    if not picked and window is recorded:
        return HookUpdate()
    return HookUpdate(
        payload={
            "window": window.window,
            "read": list[JsonValue](sorted(window.read)),
            "prompted": list[JsonValue](sorted(window.prompted.union(picked))),
        },
        note=skill_note_text([candidates[name] for name in picked]) if picked else None,
    )


def _settled_ranks(
    state: HookState,
    compact_version: int,
    excluded: frozenset[str],
    plans: tuple[HookCallPlan, ...],
    scores: Mapping[str, float],
) -> tuple[list[str], dict[str, RecallCandidate]]:
    if not plans:
        return [], {}
    first = plans[0].intent.key
    policy = SkillRankBatch.model_validate_json(plans[0].inputs_json)
    candidates: dict[str, RecallCandidate] = {}
    for index, plan in enumerate(plans):
        plan.require_state(state, phase="rank")
        key = plan.intent.key
        batch = SkillRankBatch.model_validate_json(plan.inputs_json)
        if (
            (key.agent_id, key.epoch, key.attempt_id, key.batch_id)
            != (first.agent_id, first.epoch, first.attempt_id, str(index))
            or (batch.compact_version, batch.exclude) != (compact_version, excluded)
            or (batch.threshold, batch.limit) != (policy.threshold, policy.limit)
        ):
            raise ValueError("skill recall batches belong to different plans")
        for candidate in retained_candidates(batch.candidates, batch.exclude):
            candidates[candidate.identifier] = candidate
    picked = pick_skills(
        {name: score for name, score in scores.items() if name in candidates},
        threshold=policy.threshold,
        limit=policy.limit,
    )
    return picked, candidates
