"""A Codex turn whose record holds a developer context message the reconciler's shape list does not name.

Agents 9695 and 9711 (2026-12-18) had `task_complete` and a final answer in such a record, but the
reconciler answered "ambiguous" and the turns were settled as interrupted with their replies lost:
our own parser blocked the agent. The record projection reads the same turn as completed, with the
input consumed and the final answer in place (decision 2026-12-18, rule 4).
"""

from __future__ import annotations

from base.lm.harness.codex.transcript.output_evidence import inspect_codex_rows
from base.lm.harness.codex.transcript.parse import parse_rollout
from base.lm.harness.codex.transcript.tests.support import load_lines, project, sent
from base.lm.harness.session.evidence.model import Indeterminate, InputAttempt, RecordBinding
from base.lm.harness.session.evidence.record import RecordRow
from base.lm.harness.session.transcript.entries import MAIN_RECORD

_THREAD = "01a1cef8-fc70-77a0-a68c-ed481c6ed343"
_TURN = "01a1cef8-fcef-7122-823f-3ed2bdf1ba67"
_KEY = "cid-s1-a"
_SCENARIO = "unlisted_developer_context/rollout.jsonl"


def test_the_reconciler_cannot_prove_the_turn_today() -> None:
    lines = load_lines(_SCENARIO)
    rows = [RecordRow(index, index + 1, line) for index, line in enumerate(lines)]
    attempt = InputAttempt(RecordBinding(_THREAD, _THREAD, 1), _KEY, _KEY)
    assert inspect_codex_rows(rows, attempt).output == Indeterminate("ambiguous")


def test_the_record_projection_reads_the_turn_as_completed_with_its_answer() -> None:
    rollout = parse_rollout(load_lines(_SCENARIO), record=MAIN_RECORD)
    _, projection = project(rollout, sent(_KEY, "", key="k1"))
    assert [(item.input_key, item.turn) for item in projection.deliveries] == [("k1", _TURN)]
    assert [(item.turn, item.reason) for item in projection.turns_closed] == [(_TURN, "completed")]
    replies = [draft for draft in projection.drafts if draft.kind.value == "agent_chat"]
    assert replies, "the final answer is on the timeline"
