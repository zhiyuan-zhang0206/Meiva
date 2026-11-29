# meiva:link meiva_builtins/plugins/meiva_memory/docs/meiva_memory.md

from pydantic import BaseModel, JsonValue

from base.api_contracts.preparation import HookPayload, HookUpdate, PreparationHook
from base.packages.plugins.extensions import PluginContributions

from .preparation.handoff import MEMORY_HANDOFF
from .preparation.recall import recall_delta, recall_exclusions


class RecallState(BaseModel):
    window: int = 0
    injected_paths: frozenset[str] = frozenset()


class RecallObservation(BaseModel):
    enabled: bool
    paths: frozenset[str] = frozenset()
    note: str | None = None


def prepare_recall(payload: HookPayload, compact_version: int, facts: HookPayload) -> HookUpdate:
    state = RecallState.model_validate(payload)
    observation = RecallObservation.model_validate(facts)
    if not observation.enabled:
        return HookUpdate()
    delta = recall_delta(
        state.window, compact_version, observation.paths if observation.note is not None else None
    )
    if delta is None:
        return HookUpdate()
    paths = recall_exclusions(state.injected_paths, state.window, compact_version) | delta
    ordered_paths = list[JsonValue](sorted(paths))
    return HookUpdate(
        payload={"window": max(state.window, compact_version), "injected_paths": ordered_paths},
        note=observation.note,
    )


def contribute() -> PluginContributions:
    return PluginContributions(
        preparation=(PreparationHook("passive_memory_recall", 1, prepare_recall),),
        harness_contributions=(MEMORY_HANDOFF,),
    )
