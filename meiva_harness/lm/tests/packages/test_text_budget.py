from base.packages.text_budget import (
    LengthBudget,
    Level,
    Unit,
    count_words,
    evaluate,
)


def test_words_count_mixed_scripts_without_merging_runs():
    assert count_words("hello \u4e16\u754c world") == 4
    assert count_words("\u4e16\u754cabc") == 3


def test_evaluate_reports_soft_past_the_soft_threshold_including_at_the_hard_limit():
    budget = LengthBudget(Unit.CHARS, hard=3, soft=2)
    assert evaluate("abc", budget).level is Level.SOFT
    assert evaluate("abc", budget).remaining == 0


def test_evaluate_reports_over_past_the_hard_limit_with_negative_remaining():
    verdict = evaluate("abcd", LengthBudget(Unit.CHARS, hard=3))
    assert (verdict.measured, verdict.level, verdict.remaining) == (4, Level.OVER, -1)
