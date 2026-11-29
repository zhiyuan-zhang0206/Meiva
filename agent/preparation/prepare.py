# meiva:link agent/hooks/docs/hooks.md

from collections.abc import Iterable

from base.api_contracts.preparation import (
    HookAttempt,
    HookCallPlan,
    HookDelta,
    HookPayload,
    HookSettlement,
    HookState,
    PreparationHook,
)
from base.host.boundary.json_values import is_object_dict, is_object_list

HOOK_NOTES_KEY = "hook-notes"


def prepare_hook(
    hook: PreparationHook,
    state: HookState,
    *,
    attempt_id: str,
    compact_version: int,
    observation: HookPayload,
    plans: tuple[HookCallPlan, ...] = (),
) -> HookDelta:
    _check_hook_state(hook, state, attempt_id)
    if not plans:
        return HookDelta(
            attempt_id, state, hook.prepare(state.payload, compact_version, observation)
        )
    if hook.settle is None or any(plan.intent.key.attempt_id != attempt_id for plan in plans):
        raise ValueError("cannot settle hook call plans for this hook attempt")
    return HookDelta(attempt_id, state, hook.settle(state, compact_version, plans, observation))


def plan_hook(
    hook: PreparationHook,
    state: HookState,
    *,
    attempt: HookAttempt,
    compact_version: int,
    observation: HookPayload,
) -> tuple[HookCallPlan, ...]:
    _check_hook_state(hook, state, attempt.attempt_id)
    return () if hook.plan is None else hook.plan(attempt, state, compact_version, observation)


def _check_hook_state(hook: PreparationHook, state: HookState, attempt_id: str) -> None:
    if state.hook != hook.name:
        raise ValueError(f"{state.plugin}: state belongs to {state.hook}, got {hook.name}")
    _require_unsettled(state, attempt_id)
    if hook.schema_version != state.schema_version:
        raise ValueError(
            f"unsupported preparation schema for {state.plugin}: {state.schema_version}"
        )


def _require_unsettled(state: HookState, attempt_id: str) -> None:
    if state.settled is not None and state.settled.attempt_id == attempt_id:
        raise ValueError(f"{state.plugin}.{state.hook} already settled attempt {attempt_id}")


def hook_state_after(state: HookState, delta: HookDelta) -> HookState:
    base = delta.base
    _require_unsettled(base, delta.attempt_id)
    next_state = HookState(
        base.plugin,
        base.hook,
        base.schema_version,
        base.version + 1,
        base.payload if delta.update.payload is None else delta.update.payload,
        HookSettlement(delta.attempt_id, delta.update),
    )
    if state == next_state:
        return state
    if state != base:
        raise ValueError("preparation delta was based on different hook state")
    return next_state


def synthetic_input(kind: str, prompt: str, inbound_id: int | None) -> dict[str, object]:
    return {"key": kind if inbound_id is None else f"{kind}-{inbound_id}", "prompt": prompt}


def _hook_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if not is_object_list(content):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif is_object_dict(block) and isinstance(text := block.get("text"), str):
            parts.append(text)
    return "\n".join(parts).strip()


def hook_notes(
    contents: Iterable[object], inbound_ids: Iterable[object]
) -> dict[str, object] | None:
    prompt = "\n\n".join(text for content in contents if (text := _hook_text(content)))
    if not prompt:
        return None
    first = next((iid for iid in inbound_ids if isinstance(iid, int)), None)
    return synthetic_input(HOOK_NOTES_KEY, prompt, first)
