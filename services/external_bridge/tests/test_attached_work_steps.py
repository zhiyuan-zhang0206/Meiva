from __future__ import annotations

from base.lm.harness.session import (
    entries_to_work_steps,
    is_user_display_tool,
)
from base.lm.harness.session.transcript.entries import (
    AgentText,
    Anomaly,
    AnomalyKind,
    Failure,
    Order,
    Reasoning,
    ToolCall,
    ToolResult,
    ToolStatus,
    TurnEnd,
)


def test_is_user_display_tool_recognizes_l1_display_tools() -> None:
    assert is_user_display_tool("display_to_user") is True
    assert is_user_display_tool("mcp_meiva-cluster_display_to_user") is True
    assert is_user_display_tool("Bash") is False


def test_entries_to_work_steps_maps_reasoning_tools_results_and_skips_display_tools() -> None:
    entries = [
        Reasoning(
            key="r-1",
            order=Order(1, 0),
            at="2026-12-15T10:00:05Z",
            text="Checking the failing test",
            duration_ms=2500,
        ),
        ToolCall(
            key="c-display",
            order=Order(2, 0),
            at="2026-12-15T10:00:06Z",
            call_id="call-display",
            name="mcp_meiva-cluster_display_to_user",
            tool_input={"content": "hello"},
        ),
        ToolResult(
            key="res-display",
            order=Order(3, 0),
            at="2026-12-15T10:00:06Z",
            call_id="call-display",
            content="displayed",
            status=ToolStatus.OK,
        ),
        ToolCall(
            key="c-bash",
            order=Order(4, 0),
            at="2026-12-15T10:00:07Z",
            call_id="call-bash",
            name="Bash",
            tool_input={"command": "pytest -q"},
        ),
        ToolResult(
            key="res-bash",
            order=Order(5, 0),
            at="2026-12-15T10:00:09Z",
            call_id="call-bash",
            content="12 passed",
            status=ToolStatus.OK,
            duration_ms=2000,
        ),
        ToolCall(
            key="c-bg",
            order=Order(6, 0),
            call_id="call-bg",
            name="run_command",
            tool_input={"CommandLine": "sleep 1"},
        ),
        ToolResult(
            key="res-bg",
            order=Order(7, 0),
            at="2026-12-15T10:00:10Z",
            call_id="call-bg",
            content="running",
            status=ToolStatus.BACKGROUND,
        ),
        AgentText(key="txt-1", order=Order(8, 0), text="Done"),
        Failure(key="fail-1", order=Order(9, 0), at="2026-12-15T10:00:11Z", message="boom"),
        Anomaly(
            key="anom-1",
            order=Order(10, 0),
            anomaly=AnomalyKind.UNKNOWN_TYPE,
            detail="ignored",
        ),
    ]

    steps = entries_to_work_steps(entries)
    assert [step.item_id for step in steps] == [
        "r-1",
        "c-bash",
        "res-bash",
        "c-bg",
        "res-bg",
        "fail-1",
    ]
    assert [step.kind for step in steps] == [
        "agent_reasoning",
        "agent_code",
        "code_output",
        "agent_code",
        "code_output",
        "code_output",
    ]
    assert steps[0].started_at == "2026-12-15T10:00:02.500000Z"
    assert steps[0].ended_at == "2026-12-15T10:00:05Z"
    assert steps[2].started_at == "2026-12-15T10:00:07Z"
    assert steps[2].ended_at == "2026-12-15T10:00:09Z"
    assert steps[2].activity_pending is False
    assert steps[4].activity_pending is True
    assert steps[5].payload == "boom"


def test_entries_to_work_steps_marks_only_unanswered_tool_calls_pending() -> None:
    entries = [
        ToolCall(
            key="c-open",
            order=Order(1, 0),
            at="2026-12-16T10:00:01Z",
            call_id="call-open",
            name="run_command",
            tool_input={"CommandLine": "sleep 5"},
        ),
        ToolCall(
            key="c-done",
            order=Order(2, 0),
            at="2026-12-16T10:00:02Z",
            call_id="call-done",
            name="read_file",
            tool_input={"Path": "a.py"},
        ),
        ToolResult(
            key="res-done",
            order=Order(3, 0),
            at="2026-12-16T10:00:03Z",
            call_id="call-done",
            content="ok",
            status=ToolStatus.OK,
        ),
    ]
    steps = entries_to_work_steps(entries)
    by_id = {step.item_id: step for step in steps}
    assert by_id["c-open"].activity_pending is True
    assert by_id["c-done"].activity_pending is False

    ended = entries_to_work_steps([*entries, TurnEnd(key="end", order=Order(4, 0))])
    ended_by_id = {step.item_id: step for step in ended}
    assert ended_by_id["c-open"].activity_pending is False
