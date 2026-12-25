from __future__ import annotations

from base.api_contracts.harness.arp.events import TurnCompleted, Usage
from base.lm.harness.codex.turns import (
    Bind,
    ErrorReport,
    NotificationKind,
    TurnRecord,
    binding,
    error_report,
    inbound,
    settle,
    unclaimed_text,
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
        ("item/mcpToolCall/progress", NotificationKind.MCP_TOOL_PROGRESS),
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


def test_a_name_is_adopted_only_while_the_turn_is_starting() -> None:
    announced = {"turn": {"id": "codex-turn-3"}}
    assert binding(announced, previous=None, starting=True) == Bind("codex-turn-3", discard=False)
    assert binding(announced, previous=None, starting=False) is None


def test_a_name_that_changed_mid_turn_discards_the_old_partial_state() -> None:
    bound = binding({"turn": {"id": "codex-turn-3"}}, previous="codex-turn-2", starting=True)
    assert bound is not None
    assert bound.discard is True


def test_the_reply_of_a_foreign_turn_is_every_message_it_carries() -> None:
    turn = {
        "items": [
            {"type": "agentMessage", "text": "first"},
            {"type": "commandExecution", "id": "e1"},
            {"type": "agentMessage", "text": "second"},
        ]
    }
    assert unclaimed_text(turn) == "first\nsecond"


def test_a_usage_report_accumulates_and_counts_a_step() -> None:
    record = (
        TurnRecord()
        .with_usage(Usage(input_tokens=10, output_tokens=2))
        .with_usage(Usage(input_tokens=5, output_tokens=1))
    )
    assert record.usage == Usage(input_tokens=15, output_tokens=3)
    assert record.steps == (
        Usage(input_tokens=10, output_tokens=2),
        Usage(input_tokens=5, output_tokens=1),
    )


def test_the_reply_prefers_the_final_answers() -> None:
    record = TurnRecord().with_text("looking at it", final=False).with_text("done", final=True)
    assert (record.parts, record.finals, record.text) == (
        ("looking at it", "done"),
        ("done",),
        "done",
    )


def test_a_turn_that_named_no_final_answer_keeps_everything_it_streamed() -> None:
    record = TurnRecord().with_text("one", final=False).with_text("two", final=False)
    assert record.text == "one\ntwo"


def test_a_completed_turn_settles_its_outcome_event_and_totals() -> None:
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
        steps=(usage,),
    )
    assert (settlement.totals.input_tokens, settlement.totals.output_tokens) == (125, 15)
    assert (settlement.totals.cache_read_input_tokens, settlement.totals.turns) == (80, 3)
    assert settlement.totals.cost_known is False


def test_only_the_server_status_marks_a_turn_interrupted() -> None:
    settlement = settle(
        turn_id="turn-3",
        session_id="thread-1",
        turn={"status": "interrupted"},
        record=TurnRecord(),
        totals=SessionTotals(),
    )
    assert (settlement.completed.interrupted, settlement.completed.is_error) == (True, True)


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
