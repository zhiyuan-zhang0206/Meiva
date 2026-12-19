# meiva:note
# A real session whose turn ran two tool calls in parallel: Claude writes one assistant row per call, the second a
# child of the first, and files each result under the row that carried its call. The first result therefore has
# a parent that is not the tip of the chain. The proof used to read that as a fork and refused the turn, which
# the host recorded as execution_uncertain although the turn had finished and answered.

from __future__ import annotations

import json
from pathlib import Path

from base.lm.harness.claude.transcript.output_evidence import inspect_claude_append
from base.lm.harness.session.evidence.model import (
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)

SESSION = "0190a000-0000-56f7-8532-e8bf216e989b"
INPUT_KEY = "0000000000000000000000000000000000000000000000000000000000000000"
CLOSING_ROW = "0190a000-0000-42f9-80f0-f1bbe7d9cd59"
FIXTURE = Path(__file__).parent / "fixtures" / "parallel_tool_results" / "main.jsonl"


def _attempt() -> InputAttempt:
    return InputAttempt(RecordBinding(SESSION, SESSION, 1), INPUT_KEY, INPUT_KEY)


def test_a_result_filed_under_its_own_call_row_does_not_break_the_chain() -> None:
    observed = inspect_claude_append(FIXTURE.read_bytes(), _attempt())
    assert isinstance(observed.reconciled.output, ConfirmedOutput)
    assert observed.seal_row is not None and observed.seal_row.uuid == CLOSING_ROW


def test_a_result_that_names_a_row_which_never_carried_its_call_is_still_refused() -> None:
    rows = [json.loads(line) for line in FIXTURE.read_text().splitlines()]
    results = [
        r
        for r in rows
        if r.get("type") == "user" and r.get("parentUuid") and "tool_result" in json.dumps(r)
    ]
    parallel = next(r for r in results if r["parentUuid"] != _previous_row(rows, r))
    parallel["parentUuid"] = rows[3]["uuid"]
    data = "\n".join(json.dumps(r) for r in rows).encode() + b"\n"
    observed = inspect_claude_append(data, _attempt())
    assert isinstance(observed.reconciled.output, Indeterminate)


def _previous_row(rows: list[dict[str, object]], row: dict[str, object]) -> object:
    linked = [r for r in rows if r.get("uuid")]
    return linked[linked.index(row) - 1]["uuid"]


def test_malformed_merged_send_uuids_are_ignored_without_crashing_the_parser() -> None:
    from base.lm.harness.claude.transcript.parse import ParseState, parse_row
    from base.lm.harness.session.transcript.entries import HumanInput

    row = {
        "type": "user",
        "uuid": "user-row",
        "sessionId": SESSION,
        "isSidechain": False,
        "timestamp": "2026-01-01T00:00:00Z",
        "message": {"role": "user", "content": "hello"},
        "mergedSendUuids": [{"unexpected": 1}, ["nested"], "kept", "kept", 7, None],
    }
    _, entries = parse_row(ParseState(), row, line=0)
    (entry,) = [entry for entry in entries if isinstance(entry, HumanInput)]
    assert entry.merged_wire_ids == ("kept",)

    _, entries = parse_row(ParseState(), {**row, "mergedSendUuids": {"not": "a-list"}}, line=0)
    (entry,) = [entry for entry in entries if isinstance(entry, HumanInput)]
    assert entry.merged_wire_ids == ()
