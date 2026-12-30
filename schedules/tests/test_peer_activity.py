"""A receipt belongs to its receiver window even when evidence lives on another Host."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from base.api_contracts.host.agents.peer_activity import (
    HostPeerActivity,
    PeerAgentFacts,
    PeerReceipt,
    PeerSend,
    PeerTurn,
)
from schedules.plans.self_evolution.peer_activity import summarize_peer_activity

_PARENT = UUID("0190a000-0000-7000-8000-000000000101")
_WORKER = UUID("0190a000-0000-7000-8000-000000000102")
_SILENT = UUID("0190a000-0000-7000-8000-000000000103")
_START = datetime(2026, 12, 26, 1, tzinfo=UTC)
_SEND = _START + timedelta(seconds=30)
_CUT = _START + timedelta(seconds=40)
_MATURE = _START + timedelta(minutes=5)
_DIGEST = "a" * 64


def _fixture(since: datetime, cut: datetime) -> dict[str, HostPeerActivity]:
    recv = PeerReceipt(
        inbox_id=1,
        source=_WORKER,
        operation=_DIGEST,
        received_at=_SEND,
        kind="message",
        candidate="progress",
        turn_key="receipt",
        link="linked",
    )
    recipient = PeerAgentFacts(
        agent=_PARENT,
        parent=None,
        alias=101,
        harness="meiva",
        role="visible",
        born_at=None,
        receipts=(recv, recv),
        turns=(
            PeerTurn(
                turn_key="receipt",
                started_at=_SEND,
                ended_at=_SEND,
                harness="meiva",
                kind="pure_peer",
                action="idle",
                sources=(_WORKER,),
            ),
        ),
    )
    send = PeerSend(turn_key="sending", sent_at=_SEND, operation=_DIGEST, recipient=101)
    worker = PeerAgentFacts(
        agent=_WORKER,
        parent=_PARENT,
        alias=202,
        harness="codex",
        role="worker",
        born_at=_START,
        sends=(send,),
        turns=(
            PeerTurn(
                turn_key="sending",
                started_at=_START,
                ended_at=_CUT,
                harness="codex",
                kind="birth",
                action="effective",
                sources=(_PARENT,),
                followup_work_at=_CUT + timedelta(seconds=1),
            ),
        ),
    )
    silent = PeerAgentFacts(
        agent=_SILENT,
        parent=_PARENT,
        alias=203,
        harness="claude_code",
        role="worker",
        born_at=_START + timedelta(seconds=1),
    )
    return {
        "receiver": HostPeerActivity(since=since, until=cut, observed_at=cut, agents=(recipient,)),
        "sender": HostPeerActivity(
            since=since, until=cut, observed_at=cut, agents=(worker, silent)
        ),
    }


def test_receipt_deduplication_and_mature_window_recheck() -> None:
    early_since = _START - timedelta(seconds=1)
    first = summarize_peer_activity(_fixture(early_since, _CUT), {}, ("offline",), {})
    assert first.coverage.missing_host_rate == 1 / 3
    assert first.coverage.hosts["offline"].mature_through is None
    assert first.turns.idle_rate == 1.0
    assert first.turns.by_sender_harness["codex"].idle == 1
    assert first.turns.top_receivers[str(_PARENT)].idle == 1
    assert first.deliveries.by_kind == {"message": 1}
    assert first.deliveries.sender_match == {"operation_key": 1}
    assert first.deliveries.worker_continuation == {"provisional": 1}
    assert first.deliveries.worker_continuation_rate is None
    assert first.deliveries.per_birth_message_count == {"0": 1, "1": 1}

    later_fixture = _fixture(_CUT, _MATURE)
    later = summarize_peer_activity(later_fixture, {}, (), {})
    assert later.turns.idle_rate is None
    assert later.deliveries.child_to_parent == 0
    assert later.deliveries.worker_continuation == {"next_harness_turn": 1}
    assert later.deliveries.progress_candidates == 1
    assert later.deliveries.audited_progress is None
    assert later.coverage.missing_receipt_link_rate is None
    assert (
        later.samples
        == summarize_peer_activity(dict(reversed(later_fixture.items())), {}, (), {}).samples
    )


def test_missing_host_and_empty_denominators_remain_visible() -> None:
    panel = summarize_peer_activity(
        {}, {"old-wire": _CUT.isoformat()}, ("offline",), {"offline": _START.isoformat()}
    )
    assert panel.coverage.missing_host_rate == 1.0
    assert panel.coverage.hosts["offline"].since == _START
    assert panel.coverage.hosts["old-wire"].watermark == _CUT
    assert panel.coverage.missing_sender_turn_rate is None
    assert panel.turns.idle_rate is None
    assert panel.deliveries.worker_continuation_rate is None
    assert panel.unassigned_usage_rows == 0


@pytest.mark.parametrize(
    ("recipient", "outcome", "match", "classification"),
    [
        (101, "continue", "target_time", "same_turn"),
        (None, "continue", "send_time", "same_turn"),
        (101, "no_work", "target_time", "no_work"),
        (None, "unknown", "send_time", "unobserved"),
        (None, "continue", "active_turn", "same_turn"),
        (None, "unknown", "active_turn", "unobserved"),
    ],
)
def test_send_interval_and_outcome_denominators(
    recipient: int | None, outcome: str, match: str, classification: str
) -> None:
    facts = _fixture(_START - timedelta(seconds=1), _MATURE)
    host = facts["sender"]
    worker, silent = host.agents
    send = PeerSend(
        turn_key="sending", sent_at=_START, ended_at=_SEND, operation=None, recipient=recipient
    )
    updates = {
        "kind": "pure_peer",
        "action": "uncertain",
        "followup_work_at": None,
        "last_work_at": _CUT if outcome == "continue" else None,
        "work_observed": outcome != "unknown",
    }
    updated = worker.model_copy(
        update={
            "turns": (worker.turns[0].model_copy(update=updates),),
            "sends": () if match == "active_turn" else (send,),
        }
    )
    facts["sender"] = host.model_copy(update={"agents": (updated, silent)})
    panel = summarize_peer_activity(facts, {}, (), {})
    deliveries = panel.deliveries
    rate = 1.0 if outcome == "continue" else 0.0 if outcome == "no_work" else None
    assert deliveries.worker_continuation_by_match == {match: {classification: 1}}
    assert deliveries.worker_continuation_rate == rate
    strong = match != "active_turn"
    assert deliveries.worker_strong_link_continuation_rate == (rate if strong else None)
    assert deliveries.worker_active_turn_continuation_rate == (None if strong else rate)
    assert panel.turns.pure_peer.effective == int(strong)
