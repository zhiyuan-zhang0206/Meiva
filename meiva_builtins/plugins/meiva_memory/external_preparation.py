# meiva:link meiva_builtins/plugins/meiva_memory/docs/meiva_memory.md

from pydantic import BaseModel, JsonValue

from agent.preparation.recall.memory import SearchHit, memory_request, qualifying, render_note_text
from agent.preparation.recall.query import recall_query
from base.api_contracts.preparation import (
    HookAttempt,
    HookCallPlan,
    HookPayload,
    HookState,
    HookUpdate,
    PreparationHook,
)
from base.host.env.agent_slices import MemoryRecall
from base.packages.plugins.extensions import PluginContributions

from .preparation.handoff import MEMORY_HANDOFF
from .preparation.recall import recall_delta, recall_exclusions


class RecallState(BaseModel):
    window: int = 0
    injected_paths: frozenset[str] = frozenset()


class RecallInput(BaseModel):
    eligible: bool
    isolated: bool
    compact_expected: bool
    newest_text: tuple[str, ...]
    settings: MemoryRecall


class RecallObservation(BaseModel):
    enabled: bool
    hits: tuple[SearchHit, ...] = ()
    present: frozenset[str] = frozenset()
    limit: int = 0
    threshold: float = 0


def plan_recall(
    attempt: HookAttempt,
    state: HookState,
    compact_version: int,
    facts: HookPayload,
) -> tuple[HookCallPlan, ...]:
    view = RecallInput.model_validate(facts)
    if not view.eligible or view.compact_expected:
        return ()
    recorded = RecallState.model_validate(state.payload)
    request = memory_request(
        recall_query(view.newest_text),
        view.settings,
        isolated=view.isolated,
        excluded=recall_exclusions(recorded.injected_paths, recorded.window, compact_version),
    )
    if request is None:
        return ()
    return (
        HookCallPlan.of(
            attempt,
            state,
            phase="search_and_rank",
            batch_id="0",
            fallback="skip_recall",
            inputs={
                "query": request.query,
                "k": request.limit,
                "purpose": "recall",
                "exclude": list[JsonValue](request.exclude),
                "deadline": request.deadline,
                "threshold": request.threshold,
                "compact_version": compact_version,
            },
        ),
    )


def prepare_recall(payload: HookPayload, compact_version: int, facts: HookPayload) -> HookUpdate:
    state = RecallState.model_validate(payload)
    observation = RecallObservation.model_validate(facts)
    if not observation.enabled:
        return HookUpdate()
    excluded = recall_exclusions(state.injected_paths, state.window, compact_version)
    picked = qualifying(
        observation.hits,
        threshold=observation.threshold,
        limit=observation.limit,
        present=observation.present - excluded,
    )
    delta = recall_delta(
        state.window, compact_version, {hit.path for hit in picked} if picked else None
    )
    if delta is None:
        return HookUpdate()
    return HookUpdate(
        payload={
            "window": max(state.window, compact_version),
            "injected_paths": list[JsonValue](sorted(excluded | delta)),
        },
        note=render_note_text(picked) if picked else None,
    )


def contribute() -> PluginContributions:
    return PluginContributions(
        preparation=(PreparationHook("passive_memory_recall", 1, prepare_recall, plan_recall),),
        harness_contributions=(MEMORY_HANDOFF,),
    )
