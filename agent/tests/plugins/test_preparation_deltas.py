from dataclasses import replace
from pathlib import Path

import pytest

from agent.preparation.prepare import hook_state_after, prepare_hook
from base.api_contracts.preparation import (
    HookCallIntent,
    HookCallKey,
    HookPayload,
    HookState,
    PreparationHook,
)
from base.packages.plugins.loading import FaceMode
from base.packages.plugins.loading.faces import import_faces


@pytest.fixture
def preparation_hooks(unit_home: Path) -> dict[str, PreparationHook]:
    loaded = import_faces(home=unit_home, mode=FaceMode.EXTERNAL)
    return dict(loaded.registry.preparation_hooks())


def test_recall_preserves_and_resets_the_window_without_a_note(
    preparation_hooks: dict[str, PreparationHook],
) -> None:
    hook = preparation_hooks["meiva_memory"]
    state = HookState("meiva_memory", 1, 4, {"window": 3, "injected_paths": ["b.md"]})
    observation: HookPayload = {"enabled": True, "note": "Recall", "paths": ["a.md"]}
    delta = prepare_hook(hook, state, attempt_id="a", compact_version=3, observation=observation)
    assert delta.update.note == "Recall"
    settled = hook_state_after(state, delta)
    assert settled.payload == {"window": 3, "injected_paths": ["a.md", "b.md"]}
    assert settled.version == 5
    assert hook_state_after(settled, delta) is settled
    with pytest.raises(ValueError, match="different hook state"):
        _ = hook_state_after(settled, replace(delta, attempt_id="other"))

    quiet = prepare_hook(
        hook, settled, attempt_id="b", compact_version=3, observation={"enabled": True}
    )
    assert quiet.update.note is None
    assert hook_state_after(settled, quiet) is settled
    compact = prepare_hook(
        hook, settled, attempt_id="c", compact_version=4, observation={"enabled": True}
    )
    assert compact.update.note is None
    assert hook_state_after(settled, compact).payload == {"window": 4, "injected_paths": []}


def test_panel_clears_the_write_and_rearms_after_compaction(
    preparation_hooks: dict[str, PreparationHook],
) -> None:
    hook = preparation_hooks["meiva_to_user"]
    state = HookState(
        "meiva_to_user",
        1,
        5,
        {
            "panel_written": True,
            "reminded": ["over_limit"],
            "last_seen_compact": 1,
        },
    )
    observed: HookPayload = {"words": 44, "limit": 10, "cadence": "once_per_compaction"}
    same = prepare_hook(hook, state, attempt_id="a", compact_version=1, observation=observed)
    assert same.update.note is None
    settled = hook_state_after(state, same)
    assert settled.payload["panel_written"] is False
    assert hook_state_after(settled, same) is settled

    compact = prepare_hook(hook, state, attempt_id="b", compact_version=2, observation=observed)
    assert compact.update.note is not None and "44 words" in compact.update.note
    unavailable = prepare_hook(
        hook, state, attempt_id="b", compact_version=2, observation={**observed, "words": None}
    )
    assert unavailable.update.note is None
    assert unavailable.update.payload == {
        "panel_written": False,
        "reminded": [],
        "last_seen_compact": 2,
    }


def test_call_key_is_stable_and_digest_binds_candidate_order() -> None:
    state = HookState("meiva_memory", 1, 7, {})
    key = HookCallKey(1, 2, "attempt-1", "meiva_memory", "recall", "score", "batch-0")
    original = HookCallIntent.of(key, state, {"query": "text", "candidates": ["a", "b"]})
    replay = HookCallIntent.of(key, state, {"candidates": ["a", "b"], "query": "text"})
    changed = HookCallIntent.of(key, state, {"query": "text", "candidates": ["b", "a"]})
    assert replay == original
    assert original.key.provider_key() == changed.key.provider_key()
    assert original.input_digest != changed.input_digest
    assert replace(key, batch_id="batch-1").provider_key() != key.provider_key()


def test_unknown_hook_state_schema_fails_before_preparation(
    preparation_hooks: dict[str, PreparationHook],
) -> None:
    hook = preparation_hooks["meiva_memory"]
    with pytest.raises(ValueError, match="unsupported preparation schema"):
        _ = prepare_hook(
            hook,
            HookState("meiva_memory", 9, 0, {}),
            attempt_id="attempt-1",
            compact_version=0,
            observation={},
        )
