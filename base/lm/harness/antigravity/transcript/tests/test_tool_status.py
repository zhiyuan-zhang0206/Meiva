from __future__ import annotations

import pytest

from base.lm.harness.antigravity.transcript.parse import ParseState, parse_row
from base.lm.harness.session.transcript.entries import ToolResult, ToolStatus

_STAMPS = "Created At: 2026-01-01T00:00:00Z\nCompleted At: 2026-01-01T00:00:01Z\n"
_TRUNCATED = "The tool's output was truncated because it was too long.\n\nHere is a preview:\n"


def _status(**result: object) -> ToolStatus:
    state = ParseState()
    state, _ = parse_row(
        state,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "true"}}],
        },
        offset=0,
    )
    _, entries = parse_row(state, {"type": "GENERIC", "step_index": 2, **result}, offset=1)
    (entry,) = entries
    assert isinstance(entry, ToolResult)
    return entry.status


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"status": "DONE", "content": "out", "exit_code": 0}, ToolStatus.OK),
        ({"status": "DONE", "content": "out", "exit_code": 2}, ToolStatus.ERROR),
        ({"status": "DONE", "content": _STAMPS + "Command exited with code 1."}, ToolStatus.ERROR),
        (
            {"status": "DONE", "content": _STAMPS + _TRUNCATED + "Command exited with code 1."},
            ToolStatus.ERROR,
        ),
        (
            {
                "status": "DONE",
                "content": _STAMPS + "Command exited with code 0.\nCommand exited with code 1.",
            },
            ToolStatus.OK,
        ),
        ({"status": "DONE", "content": "log: Command exited with code 1."}, ToolStatus.OK),
        ({"status": "ERROR", "content": "out"}, ToolStatus.ERROR),
        ({"status": "CANCELED", "content": "cancelled"}, ToolStatus.ABORTED),
        ({"status": "CANCELLED", "content": "cancelled"}, ToolStatus.ABORTED),
        ({"status": "RUNNING", "content": "still going"}, ToolStatus.BACKGROUND),
    ],
)
def test_a_command_outcome(row: dict[str, object], expected: ToolStatus) -> None:
    assert _status(**row) is expected
