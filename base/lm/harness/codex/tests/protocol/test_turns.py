from __future__ import annotations

from base.api_contracts.harness.arp.events import TurnCompleted, Usage
from base.lm.harness.codex.turns import (
    ErrorReport,
    NotificationKind,
    TurnRecord,
    error_report,
    inbound,
    settle,
)
from base.lm.harness.session import SessionTotals


def test_every_read_notification_is_classified_by_its_method() -> None:
    for method, kind in (
        ("item/agentMessage/delta", NotificationKind.TEXT_DELTA),
        ("item/started", NotificationKind.ITEM_STARTED),
        ("item/completed", NotificationKind.ITEM_COMPLETED),
        ("thread/tokenUsage/updated", NotificationKind.USAGE),
        ("account/rateLimits/updated", NotificationKind.RATE_LIMITS),
        ("model/rerouted", NotificationKind.MODEL_REROUTED),
        ("model/safetyBuffering/updated", NotificationKind.SAFETY_BUFFERING),
        ("modelProvider/authRecoveryStarted", NotificationKind.AUTH_RECOVERY_STARTED),
        ("modelProvider/authRecoveryCompleted", NotificationKind.AUTH_RECOVERY_COMPLETED),
        ("turn/started", NotificationKind.TURN_STARTED),
        ("turn/completed", NotificationKind.TURN_COMPLETED),
        ("error", NotificationKind.ERROR),
    ):
        message = inbound(method, {}, session_id=None)
        assert message is not None
        assert message.kind is kind


def test_a_notification_from_another_thread_is_not_ours() -> None:
    assert (
        inbound(
            "item/agentMessage/delta",
            {"threadId": "thread-elsewhere", "turnId": "codex-turn-2"},
            session_id="thread-1",
        )
        is None
    )


def test_a_thread_frame_cannot_open_a_turn_before_the_parent_thread_is_bound() -> None:
    assert (
        inbound(
            "turn/started",
            {"threadId": "thread-elsewhere", "turn": {"id": "child-turn"}},
            session_id=None,
        )
        is None
    )


def test_a_method_the_bridge_does_not_model_is_dropped() -> None:
    assert inbound("item/plan/delta", {"turnId": "codex-turn-2"}, session_id="thread-1") is None


def test_usage_reports_accumulate_for_live_diagnostics() -> None:
    record = (
        TurnRecord()
        .with_usage(Usage(input_tokens=10, output_tokens=2))
        .with_usage(Usage(input_tokens=5, output_tokens=1))
    )
    assert record.usage == Usage(input_tokens=15, output_tokens=3)


def test_live_reply_diagnostics_prefer_the_last_final_answer() -> None:
    record = (
        TurnRecord()
        .with_text("looking at it", final=False)
        .with_text("first answer", final=True)
        .with_text("done", final=True)
        .with_text("cleanup", final=False)
    )
    assert record.text == "done"


def test_a_completed_turn_reports_its_native_outcome() -> None:
    usage = Usage(input_tokens=120, output_tokens=15, cache_read_input_tokens=80)
    record = (
        TurnRecord()
        .with_usage(usage)
        .with_text("All clear.", final=True)
        .with_denial("file change")
    )
    settlement = settle(
        turn_id="turn-1",
        session_id="thread-1",
        turn={"id": "codex-turn-1", "status": "completed", "durationMs": 12},
        record=record,
        totals=SessionTotals(input_tokens=5, turns=2),
    )
    assert settlement.completed == TurnCompleted(
        turn_id="turn-1",
        session_id="thread-1",
        text="All clear.",
        subtype="completed",
        is_error=False,
        interrupted=False,
        stop_reason=None,
        num_turns=1,
        duration_ms=12,
        usage=usage,
        cost_usd=None,
        cumulative_cost_usd=None,
        permission_denials=("file change",),
    )
    assert settlement.totals.input_tokens == 125
    assert settlement.totals.turns == 3


def test_desktop_history_settles_the_recorded_sequence() -> None:
    settlement = settle(
        turn_id="turn-1",
        session_id="thread-1",
        turn={"status": "completed"},
        record=TurnRecord(parts=("first recorded message", "second recorded message")),
        totals=SessionTotals(),
    )
    assert settlement.completed.text == "first recorded message\nsecond recorded message"


def test_only_the_server_status_marks_a_turn_interrupted() -> None:
    settlement = settle(
        turn_id="turn-3",
        session_id="thread-1",
        turn={"status": "interrupted"},
        record=TurnRecord(),
        totals=SessionTotals(),
    )
    assert settlement.completed.interrupted and settlement.completed.is_error


def test_a_quota_error_code_survives_notification_and_turn_settlement() -> None:
    # The app-server ErrorNotification and TurnError schemas use codexErrorInfo.
    error = {
        "message": "credits exhausted",
        "codexErrorInfo": "usageLimitExceeded",
        "additionalDetails": None,
    }
    notice = {"threadId": "thread-a", "turnId": "turn-a", "willRetry": False, "error": error}
    assert error_report(notice) == ErrorReport("credits exhausted", "turn-a", "usageLimitExceeded")
    assert error_report({**notice, "willRetry": True}) is None
    settlement = settle(
        turn_id="turn-a",
        session_id="thread-a",
        turn={"status": "failed", "error": error},
        record=TurnRecord(),
        totals=SessionTotals(),
    )
    assert settlement.completed.error_code == "usageLimitExceeded"
