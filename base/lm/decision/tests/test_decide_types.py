from __future__ import annotations

import pytest

from base.lm.decision_types import (
    Choice,
    Score,
    estimate_tokens,
)


def test_choice_needs_two_to_255_described_options() -> None:
    assert Choice("Which?", {"a": "first", "b": "second"}).outcomes == ("a", "b")
    with pytest.raises(ValueError, match=r"2\.\.255"):
        Choice("Which?", {"a": "only one"})
    with pytest.raises(ValueError, match=r"2\.\.255"):
        Choice("Which?", {f"o{i}": "d" for i in range(256)})
    with pytest.raises(ValueError, match="description"):
        Choice("Which?", {"a": "first", "b": ""})


def test_score_needs_aligned_unique_levels_within_bounds() -> None:
    score = Score("How bad?", ("low", "high"), ("fine", "broken"))
    assert score.outcomes == ("low", "high")
    with pytest.raises(ValueError, match="one description per level"):
        Score("How bad?", ("low", "high"), ("fine",))
    with pytest.raises(ValueError, match="unique"):
        Score("How bad?", ("low", "low"), ("a", "b"))
    with pytest.raises(ValueError, match=r"2\.\.10"):
        Score("How bad?", tuple(str(i) for i in range(11)), tuple("d" * 11))
    with pytest.raises(ValueError, match=r"2\.\.10"):
        Score("How bad?", ("only",), ("one",))


def test_token_estimate_counts_non_ascii_characters_individually() -> None:
    assert estimate_tokens("abcd" * 10) == 10
    assert estimate_tokens("\u4f60\u597d\u4e16\u754c") == 4
    assert estimate_tokens("") == 0
