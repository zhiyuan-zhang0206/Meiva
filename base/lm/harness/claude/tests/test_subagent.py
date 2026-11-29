from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from base.lm.harness.claude.mapping import map_message
from base.lm.harness.claude.tests import fake_sdk as fake
from base.lm.harness.claude.tests.support import replay, start
from base.lm.harness.delivery.tests.sent import send
from base.lm.harness.events import (
    AssistantText,
    HarnessCause,
    ReasoningText,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnStarted,
    UnsolicitedOutput,
)
from base.lm.harness.session import BackgroundKind

AGENT_CALL = "toolu_AGENT"


def test_child_text_and_thinking_are_filtered() -> None:
    message = fake.AssistantMessage(
        content=[fake.ThinkingBlock(thinking="plan"), fake.TextBlock(text="ALPHA")],
        parent_tool_use_id=AGENT_CALL,
    )
    assert map_message(message, turn_id="turn-1") == []


def test_child_tool_calls_and_results_are_filtered() -> None:
    call = fake.AssistantMessage(
        content=[fake.ToolUseBlock(id="toolu_BASH", name="Bash", input={"command": "echo hi"})],
        parent_tool_use_id=AGENT_CALL,
    )
    result = fake.UserMessage(
        content=[fake.ToolResultBlock(tool_use_id="toolu_BASH", content="hi")],
        parent_tool_use_id=AGENT_CALL,
    )
    assert map_message(call, turn_id="turn-1") == []
    assert map_message(result, turn_id="turn-1") == []


def test_the_main_agents_own_tool_call_names_no_subagent() -> None:
    call = fake.AssistantMessage(content=[fake.ToolUseBlock(id="toolu_X", name="Bash", input={})])
    [event] = map_message(call, turn_id="turn-1")
    assert isinstance(event, ToolUse) and event.parent_tool_use_id is None


def test_the_main_agents_own_text_and_thinking_are_unchanged() -> None:
    message = fake.AssistantMessage(
        content=[fake.ThinkingBlock(thinking="plan"), fake.TextBlock(text="ALPHA")]
    )
    assert map_message(message, turn_id="turn-1") == [
        ReasoningText(turn_id="turn-1", text="plan"),
        AssistantText(turn_id="turn-1", text="ALPHA"),
    ]


def test_a_subagent_token_stream_is_not_the_main_agents_text() -> None:
    delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "AL"}}
    message = fake.StreamEvent(event=delta, parent_tool_use_id=AGENT_CALL)
    assert map_message(message, turn_id="turn-1") == []


async def test_child_activity_keeps_the_parent_idle_until_its_own_answer(tmp_path: Path) -> None:
    delivered: list[UnsolicitedOutput] = []
    harness = await start(tmp_path, passive=True, unsolicited=delivered.append)
    try:
        ticket = await send(harness, "spawn", key="first")
        client = harness.sdk.clients[0]
        replay(client, "subagent_background", "launch", first="first")
        launched = await ticket.outcome()
        assert launched.text == "The background agent is running."
        [running] = harness.session.background_work().items
        assert running.kind is BackgroundKind.AGENT

        replay(client, "subagent_background", "child")
        replay(client, "subagent_background", "completion")
        report = await harness.wait_for(lambda e: isinstance(e, UnsolicitedOutput))
        assert isinstance(report, UnsolicitedOutput)
        assert report.tool_use_id == AGENT_CALL
        assert report.text.splitlines() == [
            "Background task task-agent-1 reported completed.",
            "BETA",
        ]
        assert len(harness.of(TurnStarted)) == 1
        [awaited] = harness.session.background_work().items
        assert awaited.kind is BackgroundKind.TURN

        replay(client, "subagent_background", "parent_answer")
        answer = await harness.wait_for(
            lambda e: isinstance(e, TurnCompleted) and e.turn_id != ticket.turn_id
        )
        assert isinstance(answer, TurnCompleted)
        assert answer.text == "DONE" and not answer.is_error
        assert [e.usage.output_tokens for e in (launched, answer)] == [138, 138]
        _assert_parent_activity(harness.events, ticket.turn_id, answer.turn_id)
        assert not harness.session.background_work()
        assert delivered == []
    finally:
        await harness.stop()


def _assert_parent_activity(events: Sequence[object], launch_turn: str, answer_turn: str) -> None:
    [_, woken] = [e for e in events if isinstance(e, TurnStarted)]
    assert (woken.cause, woken.turn_id) == (HarnessCause.BACKGROUND_TASK, answer_turn)
    assert [e.text for e in events if isinstance(e, ReasoningText)] == ["I will spawn the agent."]
    assert [(e.turn_id, e.text) for e in events if isinstance(e, AssistantText)] == [
        (launch_turn, "The background agent is running."),
        (answer_turn, "DONE"),
    ]
    assert [(e.tool_use_id, e.parent_tool_use_id) for e in events if isinstance(e, ToolUse)] == [
        (AGENT_CALL, None)
    ]
    assert [(e.tool_use_id, e.parent_tool_use_id) for e in events if isinstance(e, ToolResult)] == [
        (AGENT_CALL, None)
    ]
