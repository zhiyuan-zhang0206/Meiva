from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from schedules.jobs.watch.main_red_watch import (
    STATE_FILE,
    WatchState,
    load_state,
    save_state,
)
from schedules.jobs.watch.main_red_watch import watch_once as _watch_once

from schedules.plans.watch.junit_cases import CaseObservation, CaseOutcome
from schedules.plans.watch.main_red import Card, Entry, Failure, RunFacts, STATE_CONFIRMED


def _primed[**P](run: Callable[P, str]) -> Callable[P, str]:
    def call(*args: P.args, **kwargs: P.kwargs) -> str:
        state_path = kwargs["state_path"]
        assert isinstance(state_path, Path)
        state = load_state(state_path)
        if state.started_at is None:
            save_state(state_path, replace(state, started_at="1970-01-01T00:00:00+00:00"))
        return run(*args, **kwargs)

    return call


watch_once = _primed(_watch_once)


FIRST = datetime(2026, 11, 10, 23, 1, tzinfo=UTC)
CASE = "tests/integration/test_schedule_runner_cleanup.py::test_runner_hard_exit_child_ownership[complete]"


def red() -> RunFacts:
    return RunFacts(
        "ci.yml",
        "red-sha",
        FIRST,
        "failure",
        (Failure(CASE, "test", job="backend shard 8/8"),),
        run_id=10,
    )


def round_once(
    tmp_path: Path,
    runs: tuple[RunFacts, ...],
    outcome: CaseOutcome,
    cards: list[Card],
    closed: list[int],
    events: list[Mapping[str, object]],
) -> None:
    def open_card(card: Card) -> int:
        cards.append(card)
        return len(cards) + 100

    watch_once(
        state_path=tmp_path / STATE_FILE,
        now=FIRST + timedelta(days=1),
        fetch=lambda _workflow, _seen: runs,
        last_start=lambda _workflow: FIRST,
        open_card=open_card,
        close_card=lambda issue_number, _why: closed.append(issue_number),
        emit=events.append,
        workflows=("ci.yml",),
        liveness=(),
        notify=None,
        read_case=lambda _entry, _run: CaseObservation(outcome, "artifact exact case evidence"),
    )


@pytest.mark.parametrize("outcome", [case for case in CaseOutcome if case != CaseOutcome.FAILED])
def test_first_opportunity_is_classified_and_cards_once(
    tmp_path: Path, outcome: CaseOutcome
) -> None:
    cards: list[Card] = []
    closed: list[int] = []
    events: list[Mapping[str, object]] = []
    round_once(tmp_path, (red(),), outcome, cards, closed, events)
    assert cards == []
    assert load_state(tmp_path / STATE_FILE).entries["ci.yml::" + CASE].opportunities == 0
    later = RunFacts("ci.yml", "new-sha", FIRST + timedelta(hours=8), "failure", (), run_id=11)
    round_once(tmp_path, (later, red()), outcome, cards, closed, events)
    assert len(cards) == 1
    assert CASE in cards[0].body
    assert "opportunities: 1" in cards[0].body
    assert outcome.value in cards[0].body
    entry = load_state(tmp_path / STATE_FILE).entries["ci.yml::" + CASE]
    assert entry.review_outcome == outcome
    assert entry.review_run_id == 11
    assert entry.opportunities == 1
    assert entry.issue_number == 101
    assert events[-1]["suspects"]
    round_once(tmp_path, (later, red()), outcome, cards, closed, events)
    assert len(cards) == 1
    assert load_state(tmp_path / STATE_FILE).entries[entry.fingerprint].opportunities == 1


def test_workflow_green_with_skip_keeps_case_open_then_exact_green_closes(tmp_path: Path) -> None:
    cards: list[Card] = []
    closed: list[int] = []
    events: list[Mapping[str, object]] = []
    round_once(tmp_path, (red(),), CaseOutcome.SKIPPED, cards, closed, events)
    later = RunFacts("ci.yml", "new-sha", FIRST + timedelta(hours=8), "success", (), run_id=11)
    round_once(tmp_path, (later,), CaseOutcome.SKIPPED, cards, closed, events)
    assert len(cards) == 1 and not closed
    rerun = replace(later, attempt=2)
    round_once(tmp_path, (rerun,), CaseOutcome.SKIPPED, cards, closed, events)
    assert load_state(tmp_path / STATE_FILE).entries["ci.yml::" + CASE].opportunities == 1
    green = replace(later, run_id=12, created_at=FIRST + timedelta(hours=9))
    round_once(tmp_path, (green,), CaseOutcome.PASSED, cards, closed, events)
    assert closed == [101]
    assert not load_state(tmp_path / STATE_FILE).entries


def test_second_red_uses_normal_confirmation_without_opportunity_card(tmp_path: Path) -> None:
    cards: list[Card] = []
    closed: list[int] = []
    events: list[Mapping[str, object]] = []
    round_once(tmp_path, (red(),), CaseOutcome.PASSED, cards, closed, events)
    later = replace(red(), run_id=11, created_at=FIRST + timedelta(hours=8))
    round_once(tmp_path, (later,), CaseOutcome.FAILED, cards, closed, events)
    assert len(cards) == 1
    assert "Single main red re-check" not in cards[0].title
    assert load_state(tmp_path / STATE_FILE).entries["ci.yml::" + CASE].state == STATE_CONFIRMED


def test_junit_second_red_confirms_and_existing_review_card_is_reused(tmp_path: Path) -> None:
    cards: list[Card] = []
    closed: list[int] = []
    events: list[Mapping[str, object]] = []
    round_once(tmp_path, (red(),), CaseOutcome.UNREADABLE, cards, closed, events)
    later = RunFacts("ci.yml", "new", FIRST + timedelta(hours=8), "failure", (), run_id=11)
    round_once(tmp_path, (later,), CaseOutcome.SKIPPED, cards, closed, events)
    assert len(cards) == 1
    second_red = replace(red(), run_id=12, created_at=FIRST + timedelta(hours=9))
    round_once(tmp_path, (second_red,), CaseOutcome.FAILED, cards, closed, events)
    assert len(cards) == 1
    assert load_state(tmp_path / STATE_FILE).entries["ci.yml::" + CASE].red_count == 2
    green = replace(later, run_id=13, created_at=FIRST + timedelta(hours=10))
    round_once(tmp_path, (green,), CaseOutcome.PASSED, cards, closed, events)
    assert closed == [101]


def test_case_failed_in_junit_is_a_second_red_not_an_opportunity_card(tmp_path: Path) -> None:
    cards: list[Card] = []
    closed: list[int] = []
    events: list[Mapping[str, object]] = []
    round_once(tmp_path, (red(),), CaseOutcome.UNREADABLE, cards, closed, events)
    later = RunFacts("ci.yml", "new", FIRST + timedelta(hours=8), "failure", (), run_id=11)
    round_once(tmp_path, (later,), CaseOutcome.FAILED, cards, closed, events)
    assert len(cards) == 1
    assert "Single main red re-check" not in cards[0].title
    assert load_state(tmp_path / STATE_FILE).entries["ci.yml::" + CASE].state == STATE_CONFIRMED


def test_late_exact_case_green_does_not_close_a_newer_red(tmp_path: Path) -> None:
    cards: list[Card] = []
    closed: list[int] = []
    events: list[Mapping[str, object]] = []
    later = RunFacts("ci.yml", "review", FIRST + timedelta(hours=1), "failure", (), run_id=11)
    middle = RunFacts("ci.yml", "middle", FIRST + timedelta(hours=2), "success", (), run_id=12)
    newest = replace(red(), head_sha="latest", created_at=FIRST + timedelta(hours=3), run_id=13)
    round_once(tmp_path, (red(),), CaseOutcome.UNREADABLE, cards, closed, events)
    round_once(tmp_path, (later,), CaseOutcome.SKIPPED, cards, closed, events)
    round_once(tmp_path, (newest,), CaseOutcome.SKIPPED, cards, closed, events)
    round_once(tmp_path, (middle,), CaseOutcome.PASSED, cards, closed, events)

    assert len(cards) == 1 and not closed
    entry = load_state(tmp_path / STATE_FILE).entries["ci.yml::" + CASE]
    assert entry.state == STATE_CONFIRMED and entry.issue_number == 101
    assert entry.last_red_position == newest.position


def test_phase_one_opportunity_is_backfilled_without_charging_or_replaying_runs(
    tmp_path: Path,
) -> None:
    cards: list[Card] = []
    closed: list[int] = []
    events: list[Mapping[str, object]] = []
    round_once(tmp_path, (red(),), CaseOutcome.UNREADABLE, cards, closed, events)
    state = load_state(tmp_path / STATE_FILE)
    name = "ci.yml::" + CASE
    later = RunFacts("ci.yml", "new", FIRST + timedelta(hours=8), "failure", (), run_id=11)
    unseen = replace(later, run_id=12, created_at=FIRST + timedelta(hours=9))
    save_state(
        tmp_path / STATE_FILE,
        replace(
            state,
            entries={name: replace(state.entries[name], opportunities=1)},
            read_attempts={"ci.yml": {11: 1}},
        ),
    )
    reads: list[int] = []

    def read_case(_entry: object, run: RunFacts) -> CaseObservation:
        reads.append(run.run_id)
        return CaseObservation(CaseOutcome.PASSED, "real case in shard 3")

    def open_card(card: Card) -> int:
        cards.append(card)
        return 101

    for _ in range(2):
        watch_once(
            state_path=tmp_path / STATE_FILE,
            now=FIRST + timedelta(days=1),
            fetch=lambda _workflow, _seen: (),
            last_start=lambda _: FIRST,
            open_card=open_card,
            close_card=lambda i, _: closed.append(i),
            emit=events.append,
            workflows=("ci.yml",),
            liveness=(),
            notify=None,
            read_case=read_case,
            review_history=lambda _: (unseen, later, red()),
        )
    assert reads == [11]
    assert len(cards) == 1
    entry = load_state(tmp_path / STATE_FILE).entries[name]
    assert entry.opportunities == 1
    assert entry.review_run_id == 11 and entry.review_outcome == CaseOutcome.PASSED


@pytest.mark.parametrize("unreadable", [False, True])
def test_unavailable_phase_one_history_still_exposes_one_review_card(
    tmp_path: Path, unreadable: bool
) -> None:

    name = "ci.yml::" + CASE
    entry = Entry(name, "suspected", "red", FIRST, "red", FIRST, 1, opportunities=1, run_id=10)
    save_state(
        tmp_path / STATE_FILE,
        WatchState({name: entry}, {"ci.yml": {11: 1}}, {}),
    )
    cards: list[Card] = []

    def history(_workflow: str) -> tuple[RunFacts, ...]:
        if unreadable:
            raise OSError("artifact service unavailable")
        return ()

    def open_card(card: Card) -> int:
        cards.append(card)
        return 101

    for _ in range(2):
        watch_once(
            state_path=tmp_path / STATE_FILE,
            now=FIRST + timedelta(days=1),
            fetch=lambda _workflow, _seen: (),
            last_start=lambda _: FIRST,
            open_card=open_card,
            close_card=lambda _id, _why: None,
            emit=lambda _payload: None,
            workflows=("ci.yml",),
            liveness=(),
            notify=None,
            read_case=lambda _entry, _run: CaseObservation(CaseOutcome.PASSED, "unused"),
            review_history=history,
        )
    assert len(cards) == 1
    state = load_state(tmp_path / STATE_FILE)
    assert state.entries[name].opportunities == 1
    assert state.entries[name].review_outcome == CaseOutcome.UNREADABLE
    assert "opportunities: 1" in cards[0].body
    assert "unreadable" in cards[0].body


def test_a_suspect_older_than_the_window_is_dropped_before_a_new_run_can_review_it(
    tmp_path: Path,
) -> None:
    cards: list[Card] = []
    events: list[Mapping[str, object]] = []
    round_once(tmp_path, (red(),), CaseOutcome.UNREADABLE, cards, [], events)
    state = load_state(tmp_path / STATE_FILE)
    name = "ci.yml::" + CASE
    save_state(
        tmp_path / STATE_FILE,
        replace(state, entries={name: replace(state.entries[name], opportunities=1)}),
    )
    later = RunFacts("ci.yml", "new", FIRST + timedelta(days=20), "success", (), run_id=11)
    reads: list[int] = []

    def read_case(_entry: object, run: RunFacts) -> CaseObservation:
        reads.append(run.run_id)
        return CaseObservation(CaseOutcome.PASSED, "real case")

    line = _watch_once(
        state_path=tmp_path / STATE_FILE,
        now=FIRST + timedelta(days=21),
        fetch=lambda _workflow, _seen: (later,),
        last_start=lambda _: FIRST,
        open_card=lambda card: cards.append(card) or 101,
        close_card=lambda _i, _why: None,
        emit=events.append,
        workflows=("ci.yml",),
        liveness=(),
        notify=None,
        read_case=read_case,
        review_history=lambda _: (later, red()),
    )

    assert cards == [] and reads == []
    assert name not in load_state(tmp_path / STATE_FILE).entries
    assert "dropped stale suspect" in line


def test_the_suspect_window_default_is_the_configured_default() -> None:
    from base.config.domains.daemon.settings import DaemonSettings
    from schedules.jobs.watch.main_red_review import SUSPECT_WINDOW

    hours = DaemonSettings.model_fields["main_red_watch_suspect_window_hours"].default
    assert timedelta(hours=hours) == SUSPECT_WINDOW


def test_a_suspect_from_before_the_ledger_started_is_not_backfilled_into_a_card(
    tmp_path: Path,
) -> None:
    cards: list[Card] = []
    events: list[Mapping[str, object]] = []
    round_once(tmp_path, (red(),), CaseOutcome.UNREADABLE, cards, [], events)
    state = load_state(tmp_path / STATE_FILE)
    name = "ci.yml::" + CASE
    started = FIRST + timedelta(hours=19)
    save_state(
        tmp_path / STATE_FILE,
        replace(
            state,
            entries={name: replace(state.entries[name], opportunities=1)},
            read_attempts={"ci.yml": {11: 1}},
            started_at=started.isoformat(),
        ),
    )
    before_start = RunFacts("ci.yml", "old", FIRST + timedelta(hours=8), "success", (), run_id=11)
    reads: list[int] = []

    def read_case(_entry: object, run: RunFacts) -> CaseObservation:
        reads.append(run.run_id)
        return CaseObservation(CaseOutcome.PASSED, "real case")

    for _ in range(2):
        _watch_once(
            state_path=tmp_path / STATE_FILE,
            now=FIRST + timedelta(hours=20),
            fetch=lambda _workflow, _seen: (),
            last_start=lambda _: FIRST,
            open_card=lambda card: cards.append(card) or 101,
            close_card=lambda _i, _why: None,
            emit=events.append,
            workflows=("ci.yml",),
            liveness=(),
            notify=None,
            read_case=read_case,
            review_history=lambda _: (before_start, red()),
        )

    assert cards == [] and reads == []
    assert name in load_state(tmp_path / STATE_FILE).entries
