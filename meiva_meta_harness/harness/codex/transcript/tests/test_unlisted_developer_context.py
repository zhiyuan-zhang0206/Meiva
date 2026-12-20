"""Unlisted developer context still permits Codex native record completion."""

from meiva_meta_harness.harness.codex.transcript.rollout import parse_rollout
from meiva_meta_harness.harness.codex.transcript.tests.support import load_lines, project, sent
from meiva_meta_harness.harness.session.transcript.entries import MAIN_RECORD

_TURN = "00000000-0000-7000-8000-000000000029"
_KEY = "cid-s1-a"
_SCENARIO = "unlisted_developer_context/rollout.jsonl"


def test_the_record_projection_reads_the_turn_as_completed_with_its_answer() -> None:
    rollout = parse_rollout(load_lines(_SCENARIO), record=MAIN_RECORD)
    _, projection = project(rollout, sent(_KEY, "", key="k1"))
    assert [(item.input_key, item.turn) for item in projection.deliveries] == [("k1", _TURN)]
    assert [(item.turn, item.reason) for item in projection.turns_closed] == [(_TURN, "completed")]
    replies = [draft for draft in projection.drafts if draft.kind.value == "agent_chat"]
    assert replies, "the final answer is on the timeline"
