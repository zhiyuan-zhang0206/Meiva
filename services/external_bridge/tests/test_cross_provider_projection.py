from __future__ import annotations

from base.lm.harness.antigravity.transcript import ParseState as AgyParseState
from base.lm.harness.antigravity.transcript import parse_row as parse_agy_row
from base.lm.harness.claude.transcript.parse import ParseState as ClaudeParseState
from base.lm.harness.claude.transcript.parse import parse_row as parse_claude_row
from base.lm.harness.codex.transcript.parse import parse_items_page
from base.lm.harness.session import entries_to_work_steps
from base.lm.harness.session.transcript.entries import AnyEntry


def test_antigravity_rows_project_to_work_steps() -> None:
    agy_state = AgyParseState()
    agy_entries: list[AnyEntry] = []
    agy_rows: list[tuple[int, dict[str, object]]] = [
        (
            0,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 1,
                "created_at": "2026-12-15T10:00:05Z",
                "thinking": "Inspect failing tests first",
                "meiva_reasoning_ms": 1500,
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                    {"name": "mcp_meiva-cluster_display_to_user", "args": {"content": "hi"}},
                ],
            },
        ),
        (
            120,
            {
                "type": "GENERIC",
                "status": "DONE",
                "step_index": 2,
                "created_at": "2026-12-15T10:00:06Z",
                "content": "1 passed\nCompleted at: 2026-12-15T10:00:07Z",
            },
        ),
    ]
    for offset, row in agy_rows:
        agy_state, parsed = parse_agy_row(agy_state, row, offset=offset)
        agy_entries.extend(parsed)
    agy_steps = entries_to_work_steps(agy_entries)
    assert [step.kind for step in agy_steps] == ["agent_reasoning", "agent_code", "code_output"]
    assert "Inspect failing tests first" in agy_steps[0].payload
    assert "run_command" in agy_steps[1].payload
    assert "1 passed" in agy_steps[2].payload
    assert agy_steps[0].started_at == "2026-12-15T10:00:05Z"
    assert agy_steps[0].ended_at == "2026-12-15T10:00:06.500000Z"


def test_claude_rows_project_to_work_steps() -> None:
    claude_state = ClaudeParseState()
    claude_entries: list[AnyEntry] = []
    claude_rows: list[dict[str, object]] = [
        {
            "type": "assistant",
            "uuid": "c-1",
            "timestamp": "2026-12-15T10:01:02Z",
            "thinkingDurationMs": 800,
            "message": {
                "id": "msg-1",
                "role": "assistant",
                "content": [{"type": "thinking", "thinking": "Check Claude path"}],
            },
        },
        {
            "type": "assistant",
            "uuid": "c-2",
            "timestamp": "2026-12-15T10:01:03Z",
            "message": {
                "id": "msg-1",
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Bash",
                        "input": {"command": "ls -la"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "uuid": "c-3",
            "timestamp": "2026-12-15T10:01:04Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": "README.md",
                        "is_error": False,
                    }
                ],
            },
        },
    ]
    for line_no, raw in enumerate(claude_rows, start=1):
        claude_state, parsed = parse_claude_row(claude_state, raw, line=line_no)
        claude_entries.extend(parsed)
    claude_steps = entries_to_work_steps(claude_entries)
    assert [step.kind for step in claude_steps] == ["agent_reasoning", "agent_code", "code_output"]
    assert "Check Claude path" in claude_steps[0].payload
    assert "Bash" in claude_steps[1].payload
    assert "README.md" in claude_steps[2].payload


def test_codex_items_project_to_work_steps() -> None:
    codex_entries = parse_items_page(
        {
            "data": [
                {
                    "turnId": "turn-cx-1",
                    "item": {
                        "type": "reasoning",
                        "id": "rs-1",
                        "summary": ["Verify Codex step projection"],
                        "content": [],
                        "startedAtMs": 1794473791000,
                        "completedAtMs": 1794473792000,
                    },
                    "startedAtMs": 1794473791000,
                    "completedAtMs": 1794473792000,
                },
                {
                    "turnId": "turn-cx-1",
                    "item": {
                        "type": "commandExecution",
                        "id": "exec-1",
                        "command": "echo hello-codex",
                        "status": "completed",
                        "aggregatedOutput": "hello-codex\n",
                        "exitCode": 0,
                        "durationMs": 50,
                        "startedAtMs": 1794473793000,
                        "completedAtMs": 1794473793050,
                    },
                    "startedAtMs": 1794473793000,
                    "completedAtMs": 1794473793050,
                },
            ]
        }
    )
    codex_steps = entries_to_work_steps(codex_entries)
    assert [step.kind for step in codex_steps] == ["agent_reasoning", "agent_code", "code_output"]
    assert "Verify Codex step projection" in codex_steps[0].payload
    assert "echo hello-codex" in codex_steps[1].payload
    assert "hello-codex" in codex_steps[2].payload
