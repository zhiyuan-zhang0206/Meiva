from __future__ import annotations

from base.api_contracts.harness.arp.events import (
    ContextCompacted,
    RateLimitObserved,
    TextDelta,
    ToolProgress,
    ToolResult,
    ToolUse,
    is_droppable,
)
from base.lm.harness.codex.mapping import (
    approval_denial,
    item_event,
    text_delta,
    token_usage_from,
)
from base.lm.harness.codex.notifications import (
    AuthRecovery,
    ModelReroute,
    SafetyBuffering,
    auth_recovery_from,
    mcp_tool_progress_from,
    model_reroute_from,
    rate_limits_from,
    safety_buffering_from,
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


def test_rate_limits_from_maps_windows_and_limit_reached_states() -> None:
    events = rate_limits_from(
        {
            "rateLimits": {
                "limitId": "codex",
                "primary": {"usedPercent": 25, "resetsAt": 1797613200, "windowDurationMins": 300},
                "secondary": {"usedPercent": 100, "resetsAt": 0, "windowDurationMins": 10080},
            }
        },
        session_id="thread-1",
    )
    assert events == [
        RateLimitObserved(
            status="allowed",
            utilization=0.25,
            resets_at=1797613200,
            rate_limit_type="primary",
            session_id="thread-1",
        ),
        RateLimitObserved(
            status="rejected",
            utilization=1.0,
            resets_at=None,
            rate_limit_type="secondary",
            session_id="thread-1",
        ),
    ]

    aliased = rate_limits_from(
        {
            "rateLimits": {
                "limitId": "codex_fast",
                "rateLimitReachedType": "rate_limit_reached",
                "primary": {"usedPercent": 40, "resetsAt": 1797613200},
                "secondary": {"usedPercent": True},
            }
        },
        session_id="thread-2",
    )
    assert aliased == [
        RateLimitObserved(
            status="rejected",
            utilization=0.4,
            resets_at=1797613200,
            rate_limit_type="codex_fast:primary",
            session_id="thread-2",
        )
    ]

    sparse = rate_limits_from({"rateLimits": {"spendControlReached": True}}, session_id="thread-3")
    assert sparse == [
        RateLimitObserved(
            status="rejected",
            utilization=None,
            resets_at=None,
            rate_limit_type="codex",
            session_id="thread-3",
        )
    ]
    assert rate_limits_from({}) == []


def test_model_reroute_and_tool_progress_and_metadata_mappers() -> None:
    assert model_reroute_from(
        {"fromModel": " gpt-6 ", "toModel": " gpt-6-safe ", "reason": "highRiskCyberActivity"}
    ) == ModelReroute(from_model="gpt-6", to_model="gpt-6-safe", reason="highRiskCyberActivity")
    assert model_reroute_from({"fromModel": "gpt-6", "toModel": "   "}) is None

    progress = mcp_tool_progress_from({"itemId": "mcp-1", "message": "50% done"}, turn_id="t-1")
    assert progress == ToolProgress(turn_id="t-1", tool_use_id="mcp-1", message="50% done")
    assert is_droppable(progress) is True
    assert mcp_tool_progress_from({"itemId": "mcp-1"}, turn_id="t-1") is None
    assert mcp_tool_progress_from({"message": "hi"}, turn_id="t-1") is None

    assert safety_buffering_from(
        {
            "model": "gpt-6",
            "showBufferingUi": True,
            "fasterModel": "gpt-6-fast",
            "reasons": ["policy", 123],
            "useCases": ["cyber"],
        }
    ) == SafetyBuffering(
        model="gpt-6",
        show_buffering_ui=True,
        faster_model="gpt-6-fast",
        reasons=("policy",),
        use_cases=("cyber",),
    )
    assert auth_recovery_from({"provider": "openai", "message": "refreshed"}) == AuthRecovery(
        provider="openai", message="refreshed"
    )
    assert (
        approval_denial("mcpServer/elicitation/request", {"serverName": "docs"})
        == "mcp elicitation: docs"
    )
    assert approval_denial("mcpServer/elicitation/request", {}) == "mcp elicitation"
