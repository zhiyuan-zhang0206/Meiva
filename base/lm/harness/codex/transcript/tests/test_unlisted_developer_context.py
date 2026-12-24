"""Unlisted developer context still permits Codex native record completion."""

from base.lm.harness.codex.transcript.rollout import RolloutReader
from base.lm.harness.codex.transcript.tests.support import load_lines, project, sent
from base.lm.harness.session.transcript.entries import MAIN_RECORD

_TURN = "00000000-0000-7000-8000-000000000029"
_KEY = "cid-basic-1"
_SCENARIO = "unlisted_developer_context/rollout.jsonl"


def test_the_record_projection_reads_the_turn_as_completed_with_its_answer() -> None:
    rollout = RolloutReader(MAIN_RECORD).entries(load_lines(_SCENARIO))
    _, projection = project(rollout, sent(_KEY, "", key="k1"))
    assert [(item.input_key, item.turn) for item in projection.deliveries] == [("k1", _TURN)]
    assert [(item.turn, item.reason) for item in projection.turns_closed] == [(_TURN, "completed")]
    replies = [draft for draft in projection.drafts if draft.kind.value == "assistant_message"]
    assert replies, "the final answer is on the timeline"
