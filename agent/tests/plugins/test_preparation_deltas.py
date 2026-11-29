from dataclasses import replace
from operator import setitem
from pathlib import Path
from typing import cast

import pytest

from agent.preparation.prepare import hook_state_after, plan_hook, prepare_hook
from agent.preparation.recall.skill_questions import RecallCandidate
from agent.preparation.recall.skills import (
    SkillRecallInput,
    plan_skill_recall,
    prepare_skill_result,
)
from base.api_contracts.preparation import (
    HookAttempt,
    HookCallIntent,
    HookCallKey,
    HookCallPlan,
    HookPayload,
    HookState,
    PreparationHook,
)
from base.host.env.agent_slices import SkillRecall
from base.packages.plugins.loading import FaceMode
from base.packages.plugins.loading.faces import import_faces

_MEMORY_INPUTS: HookPayload = {
    "eligible": True,
    "isolated": False,
    "compact_expected": False,
    "newest_text": [" newest ", "", "older"],
    "settings": {
        "passive_memory_recall_enabled": True,
        "memory_recall_inject_threshold": 0.5,
        "memory_recall_inject_max": 4,
        "memory_recall_deadline_seconds": 2.0,
        "memory_inherit_depth": 0,
    },
}


@pytest.fixture
def preparation_hooks(unit_home: Path) -> dict[str, PreparationHook]:
    loaded = import_faces(home=unit_home, mode=FaceMode.EXTERNAL)
    return dict(loaded.registry.preparation_hooks())


def test_recall_preserves_and_resets_the_window_without_a_note(
    preparation_hooks: dict[str, PreparationHook],
) -> None:
    hook = preparation_hooks["meiva_memory"]
    state = HookState("meiva_memory", hook.name, 1, 4, {"window": 3, "injected_paths": ["b.md"]})
    observation: HookPayload = {
        "enabled": True,
        "hits": [{"path": "a.md", "description": "Recall", "score": 1, "chunk": ""}],
        "present": ["a.md"],
    }
    attempt = HookAttempt(1, 2, "a")
    plans = plan_hook(hook, state, attempt=attempt, compact_version=3, observation=_MEMORY_INPUTS)
    delta = prepare_hook(
        hook, state, attempt_id="a", compact_version=3, observation=observation, plans=plans
    )
    assert delta.update.note is not None and "Recall" in delta.update.note
    settled = hook_state_after(state, delta)
    assert settled.payload == {"window": 3, "injected_paths": ["a.md", "b.md"]}
    assert settled.version == 5
    assert hook_state_after(settled, delta) is settled
    with pytest.raises(ValueError, match="different hook state"):
        _ = hook_state_after(settled, replace(delta, attempt_id="other"))

    assert settled.settled is not None and settled.settled.update == delta.update
    with pytest.raises(ValueError, match="already settled attempt a"):
        _ = prepare_hook(hook, settled, attempt_id="a", compact_version=3, observation=observation)

    quiet = prepare_hook(
        hook, settled, attempt_id="b", compact_version=3, observation={"enabled": True}
    )
    assert quiet.update.note is None
    quiet_state = hook_state_after(settled, quiet)
    assert quiet_state.payload == settled.payload
    assert quiet_state.settled is not None and quiet_state.settled.attempt_id == "b"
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
        hook.name,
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
    state = HookState("meiva_memory", "recall", 1, 7, {})
    key = HookCallKey(1, 2, "attempt-1", "meiva_memory", "recall", "score", "batch-0")
    original = HookCallIntent.of(key, state, {"query": "text", "candidates": ["a", "b"]})
    replay = HookCallIntent.of(key, state, {"candidates": ["a", "b"], "query": "text"})
    changed = HookCallIntent.of(key, state, {"query": "text", "candidates": ["b", "a"]})
    assert replay == original
    assert original.key.provider_key() == changed.key.provider_key()
    assert original.input_digest != changed.input_digest
    assert replace(key, batch_id="batch-1").provider_key() != key.provider_key()


def test_call_inputs_are_deeply_immutable_and_checked_against_the_digest() -> None:
    state = HookState("framework", "skill_recall", 1, 0, {})
    inputs: HookPayload = {"k": 1, "candidates": [{"target": "old"}]}
    plan = HookCallPlan.of(
        HookAttempt(1, 1, "a"),
        state,
        phase="rank",
        batch_id="0",
        inputs=inputs,
        fallback="skip_recall",
    )
    inputs["k"] = 100
    inputs["candidates"] = []
    with pytest.raises(TypeError):
        setitem(cast("dict[str, object]", plan.inputs), "k", 100)
    candidates = plan.inputs["candidates"]
    assert isinstance(candidates, tuple)
    with pytest.raises(TypeError):
        setitem(cast("dict[str, object]", candidates[0]), "target", "other")
    assert plan.inputs == {"k": 1, "candidates": ({"target": "old"},)}
    with pytest.raises(ValueError, match="intent digest"):
        _ = replace(plan, inputs_json=plan.inputs_json.replace("old", "other"))


def test_unknown_hook_state_schema_fails_before_preparation(
    preparation_hooks: dict[str, PreparationHook],
) -> None:
    hook = preparation_hooks["meiva_memory"]
    with pytest.raises(ValueError, match="unsupported preparation schema"):
        _ = prepare_hook(
            hook,
            HookState("meiva_memory", hook.name, 9, 0, {}),
            attempt_id="attempt-1",
            compact_version=0,
            observation={},
        )


def test_memory_plan_filters_and_binds_real_search_parameters(
    preparation_hooks: dict[str, PreparationHook],
) -> None:
    hook = preparation_hooks["meiva_memory"]
    state = HookState(
        "meiva_memory",
        hook.name,
        1,
        2,
        {
            "window": 1,
            "injected_paths": ["z.md", "a.md"],
        },
    )
    attempt = HookAttempt(35, 2, "run-1")
    inputs = _MEMORY_INPUTS
    (first,) = plan_hook(hook, state, attempt=attempt, compact_version=1, observation=inputs)
    assert first.inputs == {
        "query": "older\nnewest",
        "k": 4,
        "purpose": "recall",
        "exclude": ("a.md", "z.md"),
        "deadline": 2.0,
        "threshold": 0.5,
        "compact_version": 1,
    }
    assert first.fallback == "skip_recall"
    (compacted,) = plan_hook(hook, state, attempt=attempt, compact_version=2, observation=inputs)
    assert compacted.inputs["exclude"] == ()
    assert compacted.intent.key == first.intent.key
    assert compacted.intent.input_digest != first.intent.input_digest
    assert (
        plan_hook(
            hook,
            state,
            attempt=attempt,
            compact_version=2,
            observation={**inputs, "compact_expected": True},
        )
        == ()
    )
    delta = prepare_hook(
        hook,
        state,
        attempt_id=attempt.attempt_id,
        compact_version=2,
        observation={},
        plans=(compacted,),
    )
    assert delta.update.note is None
    assert delta.update.payload == {"window": 2, "injected_paths": []}


def test_memory_result_uses_the_issued_threshold_limit_and_exclusions(
    preparation_hooks: dict[str, PreparationHook],
) -> None:
    hook = preparation_hooks["meiva_memory"]
    state = HookState("meiva_memory", hook.name, 1, 0, {"injected_paths": ["read.md"]})
    attempt = HookAttempt(1, 2, "settings-bound")
    settings = _MEMORY_INPUTS["settings"]
    assert isinstance(settings, dict)
    inputs: HookPayload = {
        **_MEMORY_INPUTS,
        "settings": {**settings, "memory_recall_inject_max": 1},
    }
    plans = plan_hook(hook, state, attempt=attempt, compact_version=0, observation=inputs)
    facts: HookPayload = {
        "threshold": 0.0,
        "limit": 100,
        "exclude": [],
        "present": ["read.md", "best.md", "second.md", "low.md"],
        "hits": [
            {"path": entry, "description": "", "chunk": "", "score": score}
            for entry, score in (
                ("read.md", 1.0),
                ("best.md", 0.9),
                ("second.md", 0.8),
                ("low.md", 0.2),
            )
        ],
    }
    delta = prepare_hook(
        hook,
        state,
        attempt_id=attempt.attempt_id,
        compact_version=0,
        observation=facts,
        plans=plans,
    )
    assert delta.update.payload == {"window": 0, "injected_paths": ["best.md", "read.md"]}
    assert delta.update.note is not None and "best.md" in delta.update.note
    assert all(path not in delta.update.note for path in ("read.md", "second.md", "low.md"))
    facts["present"] = ["low.md"]
    suppressed = prepare_hook(
        hook,
        state,
        attempt_id=attempt.attempt_id,
        compact_version=0,
        observation=facts,
        plans=plans,
    )
    assert suppressed.update.note is None and suppressed.update.payload is None


@pytest.fixture
def skill_recall_turn() -> tuple[SkillRecallInput, HookState, HookAttempt]:
    settings = SkillRecall(
        skill_recall_enabled=True,
        skill_recall_model="test-model",
        skill_recall_threshold=0.5,
        skill_recall_peer_threshold=0.75,
        skill_recall_max=2,
        skill_recall_deadline_seconds=4,
        skill_recall_peer_messages=True,
        skill_recall_peer_gate_work_floor=0.3,
        skill_recall_peer_gate_max_chars=8,
        skill_recall_peer_gate_deadline_seconds=2,
    )
    view = SkillRecallInput(
        settings,
        False,
        False,
        False,
        "please review this",
        True,
        "conversation",
        1,
        (
            RecallCandidate("used", "Already read", "used"),
            RecallCandidate("two", "Second candidate", "two", "/skills/two/SKILL.md"),
            RecallCandidate("one", "First candidate", "one"),
        ),
    )
    state = HookState("framework", "skill_recall", 1, 4, {"window": 1, "read": ["used"]})
    attempt = HookAttempt(35, 2, "run-2")
    return view, state, attempt


def test_framework_skill_gate_fallback_retains_ordered_rank_batches(
    skill_recall_turn: tuple[SkillRecallInput, HookState, HookAttempt],
) -> None:
    view, state, attempt = skill_recall_turn
    (gate,) = plan_skill_recall(attempt, state, 1, view)
    assert gate.intent.key.phase == "peer_gate"
    assert gate.fallback == "allow_skill_ranking"
    assert str(gate.inputs["state"]).endswith("please r")
    assert plan_skill_recall(attempt, state, 1, view, gate="skipped") == ()
    batches = plan_skill_recall(attempt, state, 1, view, gate="fallback")
    assert plan_skill_recall(attempt, state, 1, view, gate="passed") == batches
    assert [batch.intent.key.batch_id for batch in batches] == ["0", "1"]
    assert "Second candidate" in str(batches[0].inputs["questions"])
    assert batches[0].inputs["exclude"] == ("used",)
    assert batches[0].inputs["threshold"] == 0.75
    shuffling = replace(view, candidates=tuple(reversed(view.candidates)))
    swapped = plan_skill_recall(attempt, state, 1, shuffling, gate="passed")
    assert swapped[0].intent.key == batches[0].intent.key
    assert swapped[0].intent.input_digest != batches[0].intent.input_digest
    quiet = prepare_skill_result(state, 2, (), None)
    assert quiet.note is None
    assert quiet.payload == {"window": 2, "read": [], "prompted": []}


def test_skill_recall_settles_with_the_issued_targets_and_paths(
    skill_recall_turn: tuple[SkillRecallInput, HookState, HookAttempt],
) -> None:
    view, state, attempt = skill_recall_turn
    batches = plan_skill_recall(attempt, state, 1, view, gate="passed")
    modified = replace(
        view,
        candidates=(
            view.candidates[0],
            view.candidates[1]._replace(target="forged", skill_md="/elsewhere/SKILL.md"),
            view.candidates[2],
        ),
    )
    changed = plan_skill_recall(attempt, state, 1, modified, gate="passed")
    assert changed[0].intent.input_digest != batches[0].intent.input_digest
    assert changed[0].inputs["questions"] == batches[0].inputs["questions"]
    result = prepare_skill_result(state, 1, batches, {"two": 0.9, "one": 0.4, "forged": 1.0})
    assert result.note is not None and "/skills/two/SKILL.md" in result.note
    assert "forged" not in result.note and "/elsewhere/SKILL.md" not in result.note
    assert result.payload == {"window": 1, "read": ["used"], "prompted": ["two"]}
