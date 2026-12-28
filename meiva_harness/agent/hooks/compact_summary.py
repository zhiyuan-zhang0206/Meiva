"""The message a compaction puts at the head of the new context."""

from __future__ import annotations

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.lm.prompt_tags import CONTEXT_SUMMARY_TAG
from meiva_harness.agent.messages import COMPACT_SUMMARY_HEADER


# meiva:note
# The whole summary travels inside a `<context-summary>` envelope so the model reads where it
# ends without conflating MH compaction with MMHR `<system_note>` events; the header inside it
# stays the classifier's one invariant.
# meiva:link meiva_harness/agent/messages/docs/message-format.md
def compose_summary_message(summary: str, *, inputs: TimestampPolicy) -> str:
    """The header + the summary, as the single text injected on the agent's
    behalf when its context is replaced. Shared by every compact path so the
    framing is identical across forced / command / spontaneous compaction.
    The header itself (with the rationale for its wording) lives in
    `meiva_harness/agent/messages/__init__.py:COMPACT_SUMMARY_HEADER`, where the
    read-side classifier keys on it."""
    # meiva:note
    # Keep the classifier heading first; the optional stamp belongs to the summary body.
    return CONTEXT_SUMMARY_TAG.wrap(f"{COMPACT_SUMMARY_HEADER}\n\n{inputs.prefix()}{summary}")
