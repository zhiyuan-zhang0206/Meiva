# meiva:note
# A real session whose turn ran two tool calls in parallel: Claude writes one assistant row per call, the second a
# child of the first, and files each result under the row that carried its call. The first result therefore has
# a parent that is not the tip of the chain. The proof used to read that as a fork and refused the turn, which
# the host recorded as execution_uncertain although the turn had finished and answered.

from __future__ import annotations

import json
import shutil
from pathlib import Path

from base.lm.harness.claude.transcript.output_evidence import inspect_claude_append
from base.lm.harness.session.evidence.model import (
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import prove_host_turn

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


def test_the_host_proves_the_turn_from_the_record_on_disk(tmp_path: Path) -> None:
    workspace = Path("/work/parallel")
    record = tmp_path / "projects" / "-work-parallel" / f"{SESSION}.jsonl"
    record.parent.mkdir(parents=True)
    _ = shutil.copyfile(FIXTURE, record)
    proof = prove_host_turn(tmp_path, workspace, SESSION, INPUT_KEY)
    assert proof.stop_id == CLOSING_ROW and proof.session_id == SESSION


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
