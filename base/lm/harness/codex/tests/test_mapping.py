from __future__ import annotations

from base.api_contracts.harness.arp.events import ContextCompacted, TextDelta, ToolResult, ToolUse
from base.lm.harness.codex.mapping import (
    item_event,
    text_delta,
    token_usage_from,
)


def test_delta_maps_to_text_delta_named_by_its_item() -> None:
    assert text_delta({"delta": "hi", "itemId": "msg-1"}, "turn-1") == [
        TextDelta(turn_id="turn-1", text="hi", block="msg-1")
    ]
    assert text_delta({"delta": "hi"}, "turn-1") == [TextDelta(turn_id="turn-1", text="hi")]
    assert text_delta({"delta": "", "itemId": "msg-1"}, "turn-1") == []


def test_command_item_maps_to_one_tool_use_and_one_result() -> None:
    started = item_event(
        {
            "item": {
                "type": "commandExecution",
                "id": "exec-1",
                "command": "echo hi",
                "cwd": "workspace",
                "status": "inProgress",
            }
        },
        phase="started",
        turn_id="turn-1",
    )
    assert started == [
        ToolUse(
            turn_id="turn-1",
            tool_use_id="exec-1",
            name="command",
            tool_input={"command": "echo hi", "cwd": "workspace"},
        )
    ]
    completed = item_event(
        {
            "item": {
                "type": "commandExecution",
                "id": "exec-1",
                "status": "completed",
                "exitCode": 2,
                "aggregatedOutput": "boom",
            }
        },
        phase="completed",
        turn_id="turn-1",
    )
    assert completed == [
        ToolResult(
            turn_id="turn-1", tool_use_id="exec-1", is_error=True, content="Exit status 2\nboom"
        )
    ]


def test_file_change_preserves_kind_and_diff_when_present() -> None:
    events = item_event(
        {
            "item": {
                "type": "fileChange",
                "id": "change-2",
                "status": "inProgress",
                "changes": [
                    {
                        "path": "demo.py",
                        "kind": {"type": "add"},
                        "diff": "@@ -0,0 +1,2 @@\n+print('hi')\n",
                    }
                ],
            }
        },
        phase="started",
        turn_id="turn-1",
    )
    assert isinstance(events[0], ToolUse)
    assert events[0].name == "patch"
    assert events[0].tool_input == {
        "paths": ["demo.py"],
        "changes": [
            {
                "path": "demo.py",
                "kind": "add",
                "diff": "@@ -0,0 +1,2 @@\n+print('hi')\n",
            }
        ],
    }


def test_unknown_item_maps_to_nothing() -> None:
    assert item_event({"item": {"type": "plan", "id": "p-1"}}, phase="completed", turn_id="t") == []
    assert (
        item_event({"item": {"type": "reasoning", "id": "r-1"}}, phase="completed", turn_id="t")
        == []
    )


def test_web_search_maps_to_tool_use_and_result() -> None:
    started = item_event(
        {"item": {"type": "webSearch", "id": "ws-1", "query": "meiva harness"}},
        phase="started",
        turn_id="turn-1",
    )
    assert started == [
        ToolUse(
            turn_id="turn-1",
            tool_use_id="ws-1",
            name="web_search",
            tool_input={"query": "meiva harness"},
        )
    ]
    completed = item_event(
        {
            "item": {
                "type": "webSearch",
                "id": "ws-1",
                "query": "meiva harness",
                "results": [{"title": "Meiva Docs"}],
            }
        },
        phase="completed",
        turn_id="turn-1",
    )
    assert completed == [
        ToolResult(
            turn_id="turn-1",
            tool_use_id="ws-1",
            is_error=False,
            content='{"query": "meiva harness", "results": [{"title": "Meiva Docs"}]}',
        )
    ]


def test_usage_reads_the_last_turn_breakdown() -> None:
    usage = token_usage_from(
        {
            "tokenUsage": {
                "last": {
                    "inputTokens": 12,
                    "cachedInputTokens": 3,
                    "cacheWriteInputTokens": 1,
                    "outputTokens": 4,
                }
            }
        }
    ).usage
    assert usage.input_tokens == 12
    assert usage.cache_read_input_tokens == 3
    assert usage.cache_creation_input_tokens == 1
    assert usage.output_tokens == 4


def test_a_completed_context_compaction_item_maps_to_context_compacted() -> None:
    item = {"item": {"type": "contextCompaction", "id": "c-1"}}
    assert item_event(item, phase="started", turn_id="turn-1") == []
    assert item_event(item, phase="completed", turn_id="turn-1") == [
        ContextCompacted(turn_id="turn-1")
    ]
