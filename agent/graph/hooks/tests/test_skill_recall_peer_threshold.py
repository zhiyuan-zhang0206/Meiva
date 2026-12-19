# meiva:note
# The peer recall threshold reflects the 2026-11-29 recall-first policy evaluated by
# re-thresholding the historical 2026-10-18 `jev-1.13.0` 999-message peer score fixture
# (`peer_recall_replay.json`): at 0.30, recall across the 428 work requests in that fixture is
# 100.0% (428/428, vs 63.3% at the former 0.70 cut, which left 157 of 428 work dispatches with no
# offer), matching the person cut (0.30). Changing the default re-opens this test.

from __future__ import annotations

from pathlib import Path

from pydantic import TypeAdapter

from base.host.env.tests.configuration import setting_float, setting_int

_PEER_THRESHOLD = setting_float("skill_recall_peer_threshold")
_THRESHOLD = setting_float("skill_recall_threshold")
_MAX = setting_int("skill_recall_max")
_WORK_FLOOR = setting_float("skill_recall_peer_gate_work_floor")

# meiva:note
# The replay rows: one per peer message, the top skill's probability and whether the message
# asked the recipient to do work.
ROWS: tuple[tuple[float, int], ...] = tuple(
    TypeAdapter(dict[str, list[tuple[float, int]]]).validate_json(
        Path(__file__).with_name("peer_recall_replay.json").read_text()
    )["rows"]
)


def _precision_and_recall(threshold: float) -> tuple[float, float]:
    offered = [work for score, work in ROWS if score >= threshold]
    hits = sum(offered)
    positives = sum(work for _score, work in ROWS)
    return hits / len(offered), hits / positives


def test_the_replay_fixture_holds_999_messages_and_428_work_requests() -> None:
    assert len(ROWS) == 999
    assert sum(work for _score, work in ROWS) == 428


def test_the_shipped_default_prioritizes_work_dispatch_recall() -> None:
    precision, recall = _precision_and_recall(_PEER_THRESHOLD)

    assert recall >= 0.99, (
        f"coverage fell to {recall:.0%}: recall-first policy must not drop dispatches"
    )
    assert precision >= 0.40, f"unscreened precision fell to {precision:.0%}"


def test_the_person_cut_is_no_stricter_than_the_peer_cut() -> None:
    assert _THRESHOLD == 0.30
    assert _PEER_THRESHOLD == 0.30
    assert _MAX == 8
    assert _WORK_FLOOR == 0.15
    assert _PEER_THRESHOLD >= _THRESHOLD


def test_the_former_strict_cut_cost_over_a_quarter_of_work_coverage() -> None:
    _precision, recall = _precision_and_recall(_PEER_THRESHOLD)
    _precision_70, recall_70 = _precision_and_recall(0.70)

    assert recall - recall_70 > 0.25, (
        f"0.70 kept {recall_70:.0%} against {recall:.0%}: expected large coverage loss"
    )
