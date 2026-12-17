from __future__ import annotations

import pytest

from base.lm.harness.claude.transcript.tests.support import entries_of, project, sent
from base.lm.harness.events import HarnessCause, TurnOrigin
from base.lm.harness.session.transcript.drafts import (
    Delivery,
    MatchBasis,
    Projection,
    TurnClosed,
    TurnObserved,
)
from base.lm.harness.session.transcript.projection import LedgerStatus, TurnLedger

OWN_FIRST = "88888888-8888-4888-8888-888888888881"
OWN_JOINED = "88888888-8888-4888-8888-888888888882"
REDO_FIRST = "77777777-7777-4777-8777-777777777771"
REDO_ABSORBED = "77777777-7777-4777-8777-777777777772"
CRASH_RUNNING = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"
CRASH_QUEUED = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2"


def _ledger(scenario: str, inputs: list[tuple[str, str]]) -> TurnLedger:
    _, projection = project(entries_of(scenario), [sent(wire, key, "") for wire, key in inputs])
    return TurnLedger().fold(projection)


def test_an_input_absorbed_into_the_clis_own_turn_belongs_to_that_turn() -> None:
    ledger = _ledger("absorbed_into_own_turn", [(OWN_FIRST, "k1"), (OWN_JOINED, "k2")])
    first, own = ledger.turns
    assert (first.origin, first.inputs, first.status) == (
        TurnOrigin.INPUT,
        ("k1",),
        LedgerStatus.COMPLETED,
    )
    assert (own.origin, own.cause, own.inputs, own.status) == (
        TurnOrigin.HARNESS,
        HarnessCause.BACKGROUND_TASK,
        ("k2",),
        LedgerStatus.COMPLETED,
    )
    assert ledger.turn_of("k2") is own
    assert ledger.pending(["k1", "k2", "k3"]) == ("k3",)
    assert ledger.redelivered == ()


def test_a_mid_turn_input_sent_again_after_resume_is_reported_as_run_twice() -> None:
    ledger = _ledger("resume_redelivery", [(REDO_FIRST, "k1"), (REDO_ABSORBED, "k2")])
    first, again = ledger.turns
    assert first.inputs == ("k1", "k2")
    assert again.inputs == ()
    assert [(item.input_key, item.turn) for item in ledger.redelivered] == [("k2", again.turn)]
    assert ledger.pending(["k1", "k2"]) == ()


def test_a_crash_leaves_the_running_turn_interrupted_and_the_queued_input_pending() -> None:
    before = _ledger("crash_queue_lost", [(CRASH_RUNNING, "k1")])
    assert before.pending(["k1", "k2"]) == ("k2",)
    ledger = _ledger("crash_queue_lost", [(CRASH_RUNNING, "k1"), (CRASH_QUEUED, "k2")])
    killed, resumed = ledger.turns
    assert (killed.inputs, killed.status, killed.superseded) == (
        ("k1",),
        LedgerStatus.INTERRUPTED,
        True,
    )
    assert (resumed.inputs, resumed.status) == (("k2",), LedgerStatus.COMPLETED)
    assert ledger.redelivered == ()


def test_an_open_last_turn_is_interrupted_only_once_no_writer_is_alive() -> None:
    ledger = TurnLedger().fold(
        Projection(
            turns_observed=(TurnObserved("t1", TurnOrigin.INPUT, None),),
            deliveries=(Delivery("k1", MatchBasis.WIRE_ID, False, "t1", "e1"),),
        )
    )
    assert ledger.open_turn is not None
    assert ledger.settled(writer_alive=True) is ledger
    ended = ledger.settled(writer_alive=False)
    assert ended.open_turn is None
    assert ended.turns[0].status is LedgerStatus.INTERRUPTED


def test_folding_in_pieces_equals_folding_at_once() -> None:
    whole = _ledger("absorbed_into_own_turn", [(OWN_FIRST, "k1"), (OWN_JOINED, "k2")])
    entries = entries_of("absorbed_into_own_turn")
    projector, first = project(entries[:6], [sent(OWN_FIRST, "k1", ""), sent(OWN_JOINED, "k2", "")])
    second = projector.feed(entries[6:])
    assert TurnLedger().fold(first).fold(second) == whole


def test_a_superseded_turn_is_settled_by_a_closing_row_read_later() -> None:
    ledger = TurnLedger().fold(
        Projection(
            turns_observed=(
                TurnObserved("t1", TurnOrigin.INPUT, None),
                TurnObserved("t2", TurnOrigin.INPUT, None),
            ),
            turns_closed=(TurnClosed("t1", "completed", offset=4),),
        )
    )
    assert [(turn.status, turn.superseded) for turn in ledger.turns] == [
        (LedgerStatus.COMPLETED, False),
        (LedgerStatus.OPEN, False),
    ]


def test_an_unknown_closing_reason_fails_fast() -> None:
    projection = Projection(
        turns_observed=(TurnObserved("t1", TurnOrigin.INPUT, None),),
        turns_closed=(TurnClosed("t1", "vanished"),),
    )
    with pytest.raises(ValueError, match="vanished"):
        _ = TurnLedger().fold(projection)


WAKE_INPUT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb4"


def test_a_fired_timer_opens_a_turn_the_cli_started_by_itself() -> None:
    ledger = _ledger("scheduled_wakeup", [(WAKE_INPUT, "k1")])
    first, woke = ledger.turns
    assert (first.inputs, first.status) == (("k1",), LedgerStatus.COMPLETED)
    assert (woke.origin, woke.cause, woke.inputs, woke.status) == (
        TurnOrigin.HARNESS,
        HarnessCause.SCHEDULED_WAKE,
        (),
        LedgerStatus.COMPLETED,
    )
