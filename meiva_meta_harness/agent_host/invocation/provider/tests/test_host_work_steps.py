from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from base.api_contracts.harness.values import TimelineItem
from base.lm.harness import (
    AssistantText,
    InputInContext,
    ReasoningDelta,
    ReasoningText,
    TextBlockCompleted,
    ToolResult,
    ToolUse,
    TurnOrigin,
    TurnStarted,
)
from meiva_meta_harness.agent_host.invocation.provider.work_steps import ProviderWorkSteps
from meiva_meta_harness.domain.timeline.visibility import evaluate_item_visibility


async def test_work_items_wait_for_input_and_keep_only_parent_activity() -> None:
    recorded: dict[str, TimelineItem] = {}

    async def publish(item: TimelineItem) -> None:
        recorded[item.item_id] = item

    work = ProviderWorkSteps(publish)
    origin = ("current-turn", 5)
    turn = origin[0]
    await work.observe(ReasoningText(turn, "A **thought**", "thought"), origin, admitted=False)
    await work.observe(
        AssistantText(turn, "MEIVA_HIDE_FROM_USER\nA private note", block="note"),
        origin,
        admitted=False,
    )
    await work.observe(ToolUse("other-turn", "wrong", "Read", {}), origin, admitted=False)
    await work.observe(
        ToolUse(turn, "child", "Grep", {}, parent_tool_use_id="parent"), origin, admitted=False
    )
    await work.observe(
        ToolUse(turn, "provider-id", "Bash", {"command": "ls -l"}), origin, admitted=False
    )
    assert not recorded
    await work.observe(InputInContext("key", *origin), origin, admitted=True)
    running = next(item for item in recorded.values() if item.kind == "tool_call_output")
    assert (running.payload, running.activity_pending) == ("", True)
    await work.observe(
        ToolResult(turn, "provider-id", True, "exit status 1"), origin, admitted=True
    )
    items = tuple(recorded.values())
    assert [(item.kind, item.payload) for item in items] == [
        ("reasoning", "A **thought**"),
        ("assistant_message", "MEIVA_HIDE_FROM_USER\nA private note"),
        ("tool_call", "ls -l"),
        ("tool_call_output", "Error\nexit status 1"),
    ]
    vis = evaluate_item_visibility(items[1])
    assert (vis.display_text, vis.user_facing) == ("A private note", False)
    assert items[2].source == "Bash" and not items[2].activity_pending


async def test_work_items_keep_more_than_64_steps_and_stop_at_a_generation_change() -> None:
    recorded: list[TimelineItem] = []

    async def publish(item: TimelineItem) -> None:
        recorded.append(item)

    work = ProviderWorkSteps(publish)
    origin = ("current-turn", 5)
    for index in range(70):
        await work.observe(ToolUse(origin[0], str(index), "Bash", {}), origin, admitted=False)
    await work.observe(InputInContext("key", *origin), origin, admitted=True)
    assert len(recorded) == 140  # Each call and its running output.
    await work.observe(TurnStarted(origin[0], TurnOrigin.INPUT, ("key",), 6), origin, admitted=True)
    await work.observe(ToolResult(origin[0], "1", False, "stale"), origin, admitted=True)
    assert len(recorded) == 140


async def test_native_tool_evidence_releases_only_its_own_call_and_result() -> None:
    recorded: dict[str, TimelineItem] = {}

    async def publish(item: TimelineItem) -> None:
        recorded[item.item_id] = item

    work = ProviderWorkSteps(publish)
    turn, generation, key = "current-turn", 5, "current-input"
    origin = (turn, generation)
    await work.observe(ToolUse(turn, "unproven", "Bash", {}), origin, admitted=False, input_key=key)
    await work.observe(
        ToolUse(turn, "proven", "Read", {}, block="agy:27:call:0", record_input_key=key),
        origin,
        admitted=False,
        input_key=key,
    )
    await work.observe(
        ToolResult(turn, "unproven", False, "unbound"), origin, admitted=False, input_key=key
    )
    await work.observe(
        ToolResult(turn, "proven", False, "bound"), origin, admitted=False, input_key=key
    )
    assert [item.payload for item in recorded.values()] == ["Read", "bound"]
    await work.observe(InputInContext(key, turn, generation), origin, admitted=True, input_key=key)
    assert [item.payload for item in recorded.values()] == ["Read", "bound", "Bash", "unbound"]


async def test_host_work_items_record_start_and_settlement() -> None:
    recorded: dict[str, TimelineItem] = {}
    now = datetime(2026, 12, 14, tzinfo=UTC)

    async def publish(item: TimelineItem) -> None:
        recorded[item.kind] = item

    work = ProviderWorkSteps(publish, clock=lambda: now)
    origin = ("turn", 1)
    await work.observe(ReasoningDelta("turn", "Thinking", "reason"), origin, admitted=True)
    assert recorded["reasoning"].started_at == now.isoformat()
    assert recorded["reasoning"].ended_at is None

    def _advance(delta: timedelta) -> datetime:
        nonlocal now
        now += delta
        return now

    await _assert_tool_lifecycle(work, recorded, origin, _advance)

    await _assert_second_reasoning_settles(work, recorded, origin, _advance)


async def test_proven_tools_before_confirm_preserve_chronological_ordinal_order() -> None:
    recorded: dict[str, tuple[int, TimelineItem]] = {}
    work: ProviderWorkSteps | None = None

    async def publish(item: TimelineItem) -> None:
        ordinal = None if work is None else work.ordinal_of(item.item_id)
        assert ordinal is not None
        recorded[item.item_id] = (ordinal, item)

    work = ProviderWorkSteps(publish)
    turn, generation, key = "turn-66", 1, "initial-key"
    origin = (turn, generation)
    await work.observe(
        ReasoningDelta(turn, "First thought", "thought-1"),
        origin,
        admitted=False,
        input_key=key,
    )
    await work.observe(
        ToolUse(turn, "t1", "Read", {}, block="agy:1:call:0", record_input_key=key),
        origin,
        admitted=False,
        input_key=key,
    )
    await work.observe(
        ToolResult(turn, "t1", False, "file-contents"),
        origin,
        admitted=False,
        input_key=key,
    )
    await work.observe(
        ReasoningDelta(turn, "Second thought", "thought-2"),
        origin,
        admitted=False,
        input_key=key,
    )
    await work.observe(
        ToolUse(turn, "t2", "Bash", {"command": "ls"}, block="agy:2:call:0", record_input_key=key),
        origin,
        admitted=False,
        input_key=key,
    )
    await work.observe(
        ToolResult(turn, "t2", False, "ok"),
        origin,
        admitted=False,
        input_key=key,
    )
    await work.observe(InputInContext(key, turn, generation), origin, admitted=True, input_key=key)
    ordered = [item for _, item in sorted(recorded.values(), key=lambda pair: pair[0])]
    assert [(item.kind, item.payload) for item in ordered] == [
        ("reasoning", "First thought"),
        ("tool_call", "Read"),
        ("tool_call_output", "file-contents"),
        ("reasoning", "Second thought"),
        ("tool_call", "ls"),
        ("tool_call_output", "ok"),
    ]


async def test_post_steering_tool_calls_with_steered_input_key_are_preserved() -> None:
    recorded: dict[str, TimelineItem] = {}

    async def publish(item: TimelineItem) -> None:
        recorded[item.item_id] = item

    work = ProviderWorkSteps(publish)
    turn, generation = "turn-66", 1
    origin = (turn, generation)
    initial_key, steered_key = "initial-key", "steered-key"
    accepted = (initial_key, steered_key)
    await work.observe(
        ToolUse(turn, "t-before", "Read", {}, block="agy:1:call:0", record_input_key=initial_key),
        origin,
        admitted=True,
        input_key=initial_key,
        input_keys=accepted,
    )
    await work.observe(
        ToolResult(turn, "t-before", False, "before"),
        origin,
        admitted=True,
        input_key=initial_key,
        input_keys=accepted,
    )
    await work.observe(
        ToolUse(
            turn,
            "t-after",
            "Bash",
            {"command": "pwd"},
            block="agy:2:call:0",
            record_input_key=steered_key,
        ),
        origin,
        admitted=True,
        input_key=initial_key,
        input_keys=accepted,
    )
    await work.observe(
        ToolResult(turn, "t-after", False, "/workspace"),
        origin,
        admitted=True,
        input_key=initial_key,
        input_keys=accepted,
    )
    await work.observe(
        ToolUse(
            turn,
            "t-foreign",
            "Bash",
            {"command": "rm -rf /"},
            block="agy:3:call:0",
            record_input_key="other-turn-key",
        ),
        origin,
        admitted=True,
        input_key=initial_key,
        input_keys=accepted,
    )
    assert [(item.kind, item.payload) for item in recorded.values()] == [
        ("tool_call", "Read"),
        ("tool_call_output", "before"),
        ("tool_call", "pwd"),
        ("tool_call_output", "/workspace"),
    ]


async def test_summary_burst_reasoning_measures_full_thinking_gap() -> None:
    recorded: dict[str, TimelineItem] = {}
    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    now = t0

    async def publish(item: TimelineItem) -> None:
        recorded[item.item_id] = item

    work = ProviderWorkSteps(publish, clock=lambda: now)
    origin = ("turn-burst", 1)
    await work.observe(
        TurnStarted("turn-burst", TurnOrigin.INPUT, ("k1",), 1), origin, admitted=True
    )
    now = t0 + timedelta(seconds=10)
    await work.observe(ReasoningDelta("turn-burst", "Summary burst 1", "r1"), origin, admitted=True)
    now = t0 + timedelta(seconds=10, milliseconds=1)
    await work.observe(ToolUse("turn-burst", "tool-1", "Read", {}), origin, admitted=True)
    now = t0 + timedelta(seconds=13)
    await work.observe(ToolResult("turn-burst", "tool-1", False, "ok"), origin, admitted=True)
    now = t0 + timedelta(seconds=25)
    await work.observe(ReasoningDelta("turn-burst", "Summary burst 2", "r2"), origin, admitted=True)
    now = t0 + timedelta(seconds=25, milliseconds=1)
    await work.observe(ToolUse("turn-burst", "tool-2", "Bash", {}), origin, admitted=True)

    reasoning_items = [item for item in recorded.values() if item.kind == "reasoning"]
    assert len(reasoning_items) == 2
    assert reasoning_items[0].started_at == t0.isoformat()
    assert reasoning_items[0].ended_at == (t0 + timedelta(seconds=10, milliseconds=1)).isoformat()
    assert reasoning_items[1].started_at == (t0 + timedelta(seconds=13)).isoformat()
    assert reasoning_items[1].ended_at == (t0 + timedelta(seconds=25, milliseconds=1)).isoformat()


async def test_parallel_calls_each_run_in_the_row_after_their_own_call() -> None:
    order: list[str] = []
    recorded: dict[str, TimelineItem] = {}
    t0 = datetime(2026, 12, 23, tzinfo=UTC)
    now = t0

    async def publish(item: TimelineItem) -> None:
        if item.item_id not in recorded:
            order.append(item.item_id)
        recorded[item.item_id] = item

    def rows() -> list[tuple[str, str, float | None, float | None]]:
        def since(stamp: str | None) -> float | None:
            return None if stamp is None else (datetime.fromisoformat(stamp) - t0).total_seconds()

        items = [recorded[item_id] for item_id in order]
        return [(i.kind, i.payload, since(i.started_at), since(i.ended_at)) for i in items]

    work = ProviderWorkSteps(publish, clock=lambda: now)
    origin = ("turn", 1)
    await work.observe(TurnStarted("turn", TurnOrigin.INPUT, ("k",), 1), origin, admitted=True)
    for second, name in ((1, "one"), (3, "two")):
        now = t0 + timedelta(seconds=second)
        call = ToolUse("turn", name, "Bash", {"command": name})
        await work.observe(call, origin, admitted=True)
    assert rows() == [
        ("tool_call", "one", 0, 1),
        ("tool_call_output", "", 1, None),
        ("tool_call", "two", 1, 3),
        ("tool_call_output", "", 3, None),
    ]
    # The second call finishes first, and the first one reports twice.
    for second, name, text in ((5, "two", "2"), (8, "one", "1"), (9, "one", "again")):
        now = t0 + timedelta(seconds=second)
        await work.observe(ToolResult("turn", name, False, text), origin, admitted=True)
    assert rows() == [
        ("tool_call", "one", 0, 1),
        ("tool_call_output", "1", 1, 8),
        ("tool_call", "two", 1, 3),
        ("tool_call_output", "2", 3, 5),
    ]


async def _assert_second_reasoning_settles(
    work: ProviderWorkSteps,
    recorded: dict[str, TimelineItem],
    origin: tuple[str, int],
    advance: Callable[[timedelta], datetime],
) -> None:
    await work.observe(ReasoningDelta("turn", "Second thought", "second"), origin, admitted=True)
    settled = advance(timedelta(seconds=4))
    await work.observe(TextBlockCompleted("turn", "second", "reasoning"), origin, admitted=True)
    assert recorded["reasoning"].ended_at == settled.isoformat()


async def _assert_tool_lifecycle(
    work: ProviderWorkSteps,
    recorded: dict[str, TimelineItem],
    origin: tuple[str, int],
    advance: Callable[[timedelta], datetime],
) -> None:
    started = advance(timedelta(seconds=2))
    await work.observe(ToolUse("turn", "tool", "Read", {}), origin, admitted=True)
    assert recorded["reasoning"].ended_at == started.isoformat()
    assert recorded["reasoning"].activity_pending is None
    assert recorded["tool_call"].started_at == started.isoformat()
    # The call ends when it is written; the time it runs is its output's.
    assert recorded["tool_call"].ended_at == started.isoformat()
    assert recorded["tool_call"].activity_pending is None
    assert recorded["tool_call_output"].started_at == started.isoformat()
    assert recorded["tool_call_output"].ended_at is None
    assert recorded["tool_call_output"].activity_pending is True
    ended = advance(timedelta(seconds=3))
    await work.observe(ToolResult("turn", "tool", False, "Done"), origin, admitted=True)
    assert recorded["tool_call"].ended_at == started.isoformat()
    assert recorded["tool_call_output"].started_at == started.isoformat()
    assert recorded["tool_call_output"].ended_at == ended.isoformat()
    assert recorded["tool_call_output"].activity_pending is None
