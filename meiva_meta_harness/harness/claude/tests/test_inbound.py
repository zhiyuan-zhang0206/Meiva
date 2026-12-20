from __future__ import annotations

from dataclasses import dataclass

from claude_agent_sdk.types import RateLimitEvent, RateLimitInfo

from base.api_contracts.harness.arp.events import (
    AssistantText,
    RateLimitObserved,
    ReasoningText,
    SessionStarted,
    TextDelta,
    ToolUse,
)
from meiva_meta_harness.harness.claude.inbound import (
    BackgroundTasks,
    MessageKind,
    SessionIdentity,
    assistant_texts,
    counts_as_step,
    is_tool_result,
    message_kind,
    started_identity,
)
from meiva_meta_harness.harness.claude.mapping import map_message


def test_the_class_name_decides_which_kind_a_message_is() -> None:
    assert message_kind("ResultMessage") is MessageKind.RESULT
    assert message_kind("TaskNotificationMessage") is MessageKind.TASK_NOTIFICATION
    assert message_kind("TaskStartedMessage") is MessageKind.TASK_STARTED
    assert message_kind("TaskUpdatedMessage") is MessageKind.TASK_UPDATED
    assert message_kind("TaskProgressMessage") is MessageKind.SESSION
    assert message_kind("RateLimitEvent") is MessageKind.SESSION
    assert message_kind("SystemMessage") is MessageKind.SESSION
    assert message_kind("AssistantMessage") is MessageKind.TURN
    assert message_kind("AMessageAFutureSdkAdds") is MessageKind.TURN


def test_a_user_message_is_a_tool_result_only_when_it_carries_a_tool_result_block() -> None:
    @dataclass
    class ToolResultBlock:
        tool_use_id: str

    @dataclass
    class UserMessage:
        content: object

    assert is_tool_result(UserMessage([ToolResultBlock("t1")]))
    assert not is_tool_result(UserMessage("an input echo"))
    assert not is_tool_result(UserMessage([]))


def test_a_step_is_an_assistant_message_that_produced_text_or_a_tool_call() -> None:
    text = AssistantText(turn_id="turn-1", text="hi")
    tool = ToolUse(turn_id="turn-1", tool_use_id="toolu-1", name="Bash", tool_input={})
    reasoning = ReasoningText(turn_id="turn-1", text="thinking")

    assert counts_as_step("AssistantMessage", [text]) is True
    assert counts_as_step("AssistantMessage", [reasoning, tool]) is True
    assert counts_as_step("AssistantMessage", [reasoning]) is False
    assert counts_as_step("UserMessage", [text]) is False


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


def test_sdk_rate_limit_event_keeps_rejection_and_reset() -> None:
    event = RateLimitEvent(
        rate_limit_info=RateLimitInfo(
            status="rejected", resets_at=1797613200, rate_limit_type="five_hour"
        ),
        uuid="fixture-rate-limit",
        session_id="session",
    )
    assert map_message(event, turn_id="turn") == [
        RateLimitObserved("rejected", None, 1797613200, "five_hour", "turn", "session")
    ]
