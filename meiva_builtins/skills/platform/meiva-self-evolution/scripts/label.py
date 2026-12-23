# meiva:note
# The outcome tier of one record. `unknown` when the record names why it cannot be judged; `failed`
# when the last thing the agent did failed; `fumbled` when it crossed a re-prompt, correction,
# peer-feedback, tool-failure or compaction threshold; `ok` when no negative signal fired, which is
# not a statement that the work was good.
# meiva:link meiva_builtins/skills/platform/meiva-self-evolution/docs/collection.md
from __future__ import annotations

from record_shape import RecordBody

# Thresholds: a run is "fumbled" once any single signal crosses these.
FUMBLE_MIN_REPROMPTS = 2
FUMBLE_MIN_COMPACTIONS = 3
FUMBLE_MIN_TOOL_FAILURES = 3
FUMBLE_TURNS_PER_TOOL_FAILURE = 10


def label(rec: RecordBody) -> str:
    if rec["unknown_reason"] is not None:
        return "unknown"
    if rec["ended_in_failure"]:
        return "failed"
    # A few tool failures are normal exploration: three for a short run, then one per ten turns.
    tool_failure_limit = max(
        FUMBLE_MIN_TOOL_FAILURES, -(-rec["turns"] // FUMBLE_TURNS_PER_TOOL_FAILURE)
    )
    fumbled = (
        rec["corrections"]
        or rec["peer_feedback"]
        or len(rec["followup_prompts"]) >= FUMBLE_MIN_REPROMPTS
        or rec["tool_failures"] >= tool_failure_limit
        or rec["compactions"] >= FUMBLE_MIN_COMPACTIONS
    )
    return "fumbled" if fumbled else "ok"
