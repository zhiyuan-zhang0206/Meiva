# meiva:link agent/hooks/docs/hooks.md

from collections.abc import Iterable

from base.api_contracts.preparation import HookDelta, HookPayload, HookState, PreparationHook
from base.host.boundary.json_values import is_object_dict, is_object_list

HOOK_NOTES_KEY = "hook-notes"


def prepare_hook(
    hook: PreparationHook,
    state: HookState,
    *,
    attempt_id: str,
    compact_version: int,
    observation: HookPayload,
) -> HookDelta:
    if hook.schema_version != state.schema_version:
        raise ValueError(
            f"unsupported preparation schema for {state.plugin}: {state.schema_version}"
        )
    return HookDelta(attempt_id, state, hook.prepare(state.payload, compact_version, observation))


def hook_state_after(state: HookState, delta: HookDelta) -> HookState:
    payload = delta.update.payload
    next_state = (
        delta.base
        if payload is None
        else HookState(
            delta.base.plugin,
            delta.base.schema_version,
            delta.base.version + 1,
            payload,
            delta.attempt_id,
        )
    )
    if state == next_state:
        return state
    if state != delta.base:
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
