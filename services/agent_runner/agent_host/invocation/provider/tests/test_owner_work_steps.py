import pytest

from base.lm.harness import (
    InputInContext,
    ReasoningText,
    ToolResult,
    ToolUse,
    TurnOrigin,
    TurnStarted,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerWorkName,
    OwnerWorkStep,
)
from services.agent_runner.agent_host.invocation.provider.work_steps import (
    ProviderWorkSteps,
    safe_work_name,
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("ToolSearch", "Search"),
        ("WebSearch", "Web search"),
        ("Bash", "Run command"),
        ("WebFetch", "Read webpage"),
        ("list_dir", "List files"),
        ("shell_command", "Run command"),
        ("read_file", "Read file"),
        ("write_file", "Write file"),
        ("mcp:meiva_owner/spawn_agent", "Delegate"),
        ("mcp__private_server__private_tool", "Use MCP tool"),
        ("token fixture-secret", "Tool"),
    ],
)
def test_work_names_are_fixed_public_labels(source: str, expected: OwnerWorkName) -> None:
    assert safe_work_name(source) == expected


async def test_work_steps_wait_for_input_and_keep_only_parent_tool_state() -> None:
    recorded: list[OwnerWorkStep] = []

    async def publish(step: OwnerWorkStep) -> None:
        recorded.append(step)

    steps = ProviderWorkSteps(publish)
    origin = ("verified-front-turn", 5)
    await steps.observe(ReasoningText(origin[0], "private-thought"), origin, admitted=False)
    await steps.observe(ToolUse("another-turn", "wrong-parent", "Read", {}), origin, admitted=False)
    await steps.observe(
        ToolUse(origin[0], "child-private-id", "Grep", {}, parent_tool_use_id="parent"),
        origin,
        admitted=False,
    )
    start = ToolUse(origin[0], "provider-private-id", "Read", {"path": "/private-name"})
    await steps.observe(start, origin, admitted=False)
    assert recorded == []
    await steps.observe(InputInContext("expected", *origin), origin, admitted=True)
    await steps.observe(start, origin, admitted=True)
    await steps.observe(
        ToolResult(
            origin[0], start.tool_use_id, False, "child output", parent_tool_use_id="parent"
        ),
        origin,
        admitted=True,
    )
    await steps.observe(
        ToolResult(origin[0], start.tool_use_id, True, "secret"), origin, admitted=True
    )
    await steps.observe(
        ToolResult(origin[0], start.tool_use_id, False, "late"), origin, admitted=True
    )
    assert recorded == [
        OwnerWorkStep(id="1", name="Read file", status="running"),
        OwnerWorkStep(id="1", name="Read file", status="failed"),
    ]


async def test_all_buffered_steps_publish_without_crossing_generations() -> None:
    recorded: list[OwnerWorkStep] = []

    async def publish(step: OwnerWorkStep) -> None:
        recorded.append(step)

    steps = ProviderWorkSteps(publish)
    origin = ("verified-front-turn", 5)
    for index in range(129):
        await steps.observe(ToolUse(origin[0], str(index), "Bash", {}), origin, admitted=False)
    await steps.observe(ToolResult(origin[0], "0", False, "private"), origin, admitted=False)
    await steps.observe(InputInContext("expected", *origin), origin, admitted=True)
    assert len(recorded) == 129
    assert recorded[0] == OwnerWorkStep(id="1", name="Run command", status="completed")
    assert recorded[-1] == OwnerWorkStep(id="129", name="Run command", status="running")
    await steps.observe(ToolResult(origin[0], "128", False, "private"), origin, admitted=True)
    assert recorded[-1] == OwnerWorkStep(id="129", name="Run command", status="completed")
    await steps.observe(
        TurnStarted(origin[0], TurnOrigin.INPUT, ("expected",), 6), origin, admitted=True
    )
    await steps.observe(ToolResult(origin[0], "1", False, "private"), origin, admitted=True)
    assert len(recorded) == 130


async def test_native_tool_evidence_releases_only_its_own_call_and_result() -> None:
    recorded: list[OwnerWorkStep] = []

    async def publish(step: OwnerWorkStep) -> None:
        recorded.append(step)

    steps = ProviderWorkSteps(publish)
    turn, generation, key = "current-turn", 5, "current-input"
    origin = (turn, generation)
    for event in (
        ToolUse(turn, "unproven", "Bash", {}, block="agy:23:call:0"),
        ToolUse(turn, "blank-block", "Grep", {}, block="", record_input_key=key),
        ToolUse(turn, "wrong-input", "ls", {}, block="agy:24:call:0", record_input_key="prior"),
        ToolUse("other-turn", "foreign", "Grep", {}, block="agy:25:call:0", record_input_key=key),
        ToolUse(
            turn,
            "child",
            "Read",
            {},
            parent_tool_use_id="parent",
            block="agy:26:call:0",
            record_input_key=key,
        ),
    ):
        await steps.observe(event, origin, admitted=False, input_key=key)
    assert recorded == []
    projected = ToolUse(turn, "proven", "Read", {}, block="agy:27:call:0", record_input_key=key)
    await steps.observe(projected, origin, admitted=False, input_key=key)
    await steps.observe(
        ToolResult(turn, "unproven", False, "private"), origin, admitted=False, input_key=key
    )
    await steps.observe(
        ToolResult("other-turn", "proven", False, "private"), origin, admitted=False, input_key=key
    )
    await steps.observe(
        ToolResult(turn, "proven", False, "private", parent_tool_use_id="parent"),
        origin,
        admitted=False,
        input_key=key,
    )
    assert recorded == [OwnerWorkStep(id="4", name="Read file", status="running")]
    await steps.observe(
        ToolResult(turn, "proven", True, "private"), origin, admitted=False, input_key=key
    )
    await steps.observe(InputInContext(key, turn, generation), origin, admitted=True, input_key=key)
    assert recorded == [
        OwnerWorkStep(id="4", name="Read file", status="running"),
        OwnerWorkStep(id="4", name="Read file", status="failed"),
        OwnerWorkStep(id="1", name="Run command", status="completed"),
        OwnerWorkStep(id="2", name="Search", status="running"),
        OwnerWorkStep(id="3", name="List files", status="running"),
    ]
