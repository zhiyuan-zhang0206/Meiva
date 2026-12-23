"""`base/lm/effort.coerce_effort` unit tests — the one public effort contract.

The entry-point tests (test_web / test_understand) cover the same contract
through the public APIs; these pin the shared function directly.
"""

from __future__ import annotations

import pytest

from base.api_contracts.harness.model.reasoning_effort import (
    ReasoningEffort,
    coerce_effort,
    nearest_effort,
)


def test_coerce_effort_normalizes_literals_and_members() -> None:
    """Both spellings of a level — the enum member and its literal string —
    normalize to the same enum value."""
    assert coerce_effort("low", example="x") == ReasoningEffort.LOW
    assert coerce_effort(ReasoningEffort.LOW, example="x") == ReasoningEffort.LOW
    assert coerce_effort("max", example="x") == ReasoningEffort.MAX
    assert coerce_effort(ReasoningEffort.XHIGH, example="x") == ReasoningEffort.XHIGH


def test_coerce_effort_rejects_unknown_values() -> None:
    """Unknown strings fail fast; `minimal` is gemini-internal (a
    thinking_level, not a public effort level) and is rejected here."""
    with pytest.raises(ValueError, match="effort"):
        coerce_effort("ultra", example="x")
    with pytest.raises(ValueError, match="effort"):
        coerce_effort("minimal", example="x")


@pytest.mark.parametrize(
    ("effort", "levels", "nearest"),
    [
        ("low", ("high", "max"), "high"),
        ("medium", ("max", "low"), "low"),
        ("medium", ("max", "low"), "low"),
    ],
)
def test_nearest_effort_does_not_exceed_the_request_unless_every_level_does(
    effort: str, levels: tuple[str, ...], nearest: str
) -> None:
    assert nearest_effort(effort, levels) == nearest
