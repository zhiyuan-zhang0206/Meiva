from __future__ import annotations

from base.api_contracts.harness.arp.events import (
    AssistantText,
    RateLimitObserved,
    ReasoningText,
    SessionStarted,
    TextDelta,
    ToolUse,
)
from base.lm.harness.claude.inbound import (
    BackgroundTasks,
    MessageKind,
    SessionIdentity,
    assistant_texts,
    counts_as_step,
    is_tool_result,
    message_kind,
    started_identity,
)
from base.lm.harness.claude.mapping import map_message, parse_assistant_error


def test_frame_type_and_subtype_decide_message_kind() -> None:
    assert message_kind({"type": "result", "subtype": "success"}) is MessageKind.RESULT
    assert (
        message_kind({"type": "system", "subtype": "task_notification"})
        is MessageKind.TASK_NOTIFICATION
    )
    assert message_kind({"type": "system", "subtype": "task_started"}) is MessageKind.TASK_STARTED
    assert message_kind({"type": "system", "subtype": "task_updated"}) is MessageKind.TASK_UPDATED
    assert message_kind({"type": "system", "subtype": "task_progress"}) is MessageKind.SESSION
    assert message_kind({"type": "system", "subtype": "init"}) is MessageKind.SESSION
    assert message_kind({"type": "system", "subtype": "future_subtype"}) is MessageKind.SESSION
    assert message_kind({"type": "rate_limit_event"}) is MessageKind.SESSION
    assert message_kind({"type": "future_top_level_event"}) is MessageKind.SESSION
    assert message_kind({"type": "assistant"}) is MessageKind.TURN
    assert message_kind({"type": "user"}) is MessageKind.TURN
    assert message_kind({"type": "stream_event"}) is MessageKind.TURN


def test_a_user_message_is_a_tool_result_only_when_it_carries_a_tool_result_block() -> None:
    assert is_tool_result(
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]}}
    )
    assert not is_tool_result({"type": "user", "message": {"content": "an input echo"}})
    assert not is_tool_result({"type": "user", "message": {"content": []}})


def test_a_step_is_an_assistant_message_that_produced_text_or_a_tool_call() -> None:
    text = AssistantText(turn_id="turn-1", text="hi")
    tool = ToolUse(turn_id="turn-1", tool_use_id="toolu-1", name="Bash", tool_input={})
    reasoning = ReasoningText(turn_id="turn-1", text="thinking")

    assert counts_as_step({"type": "assistant"}, [text]) is True
    assert counts_as_step({"type": "assistant"}, [reasoning, tool]) is True
    assert counts_as_step({"type": "assistant"}, [reasoning]) is False
    assert counts_as_step({"type": "user"}, [text]) is False


def test_the_turns_text_is_its_assistant_text_and_nothing_else() -> None:
    events = [
        TextDelta(turn_id="turn-1", text="par"),
        AssistantText(turn_id="turn-1", text="one"),
        ReasoningText(turn_id="turn-1", text="a thought"),
        AssistantText(turn_id="turn-1", text="two"),
    ]

    assert assistant_texts(events) == ("one", "two")
    assert assistant_texts([]) == ()


def test_a_started_task_stays_open_until_a_report_or_a_terminal_update() -> None:
    tasks = BackgroundTasks().started("t1").started("t2")

    assert tasks.open_task_ids == ("t1", "t2")
    assert tasks.reported("t1").open_task_ids == ("t2",)
    assert tasks.started("").open_task_ids == ("t1", "t2")
    assert BackgroundTasks().open_task_ids == ()


def test_only_a_terminal_status_closes_a_task() -> None:
    tasks = BackgroundTasks().started("t1").started("t2")

    for status in ("completed", "failed", "stopped", "killed"):
        assert tasks.updated("t1", status).open_task_ids == ("t2",), status
    assert tasks.updated("t1", "running").open_task_ids == ("t1", "t2")
    assert tasks.updated("t1", None).open_task_ids == ("t1", "t2")


def test_the_init_names_the_session_and_the_model_unless_it_reports_neither() -> None:
    named = SessionStarted(session_id="sess-a", model="model-a", cwd=None)
    blank = SessionStarted(session_id="", model=None, cwd=None)

    assert started_identity(named, session_id="sess-old", model="model-old") == SessionIdentity(
        session_id="sess-a", model="model-a"
    )
    assert started_identity(blank, session_id="sess-old", model="model-old") == SessionIdentity(
        session_id="sess-old", model="model-old"
    )


def test_raw_rate_limit_event_keeps_rejection_and_reset() -> None:
    event = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "rejected",
            "resetsAt": 1797613200,
            "rateLimitType": "five_hour",
        },
        "uuid": "fixture-rate-limit",
        "session_id": "session",
    }
    assert map_message(event, turn_id="turn") == [
        RateLimitObserved("rejected", None, 1797613200, "five_hour", "turn", "session")
    ]


def test_raw_assistant_frame_preserves_is_api_error_message() -> None:
    frame = {
        "type": "assistant",
        "isApiErrorMessage": True,
        "apiErrorStatus": 401,
        "message": {
            "model": "<synthetic>",
            "content": [{"type": "text", "text": "Authentication expired"}],
        },
    }
    error = parse_assistant_error(frame)
    assert error is not None
    assert error.api_error_status == 401
    assert error.text == "Authentication expired"
    assert map_message(frame, turn_id="turn-1") == []


def test_unknown_frame_maps_to_empty_events() -> None:
    assert map_message({"type": "future_event"}, turn_id="turn-1") == []
    assert map_message({"type": "system", "subtype": "future_subtype"}, turn_id=None) == []
