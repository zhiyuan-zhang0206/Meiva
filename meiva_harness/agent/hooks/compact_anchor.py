"""The compaction LLM call behind a summary, kept so the boundary checkpoint can record it."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.lm.pricing import Unpriced
from base.lm.prompt_tags import CONTEXT_SUMMARY_TAG
from meiva_harness.agent.messages import COMPACT_SUMMARY_HEADER
from meiva_harness.history.closing_request import ClosingRequest
from meiva_harness.lm.usage_reading import usage_of


class SummaryText(str):
    """A compaction summary that remembers the LLM call which produced it.

    `closing` is that call as a `ClosingRequest` (its provider input tokens, model and the
    instruction's size), the anchor a sealed segment's tail is priced from. A plain `str` summary (agent-written) has none. It is a `str` so every consumer of the summary text is unchanged.
    """

    closing: ClosingRequest | None

    def __new__(cls, text: str, closing: ClosingRequest | None = None) -> SummaryText:
        obj = super().__new__(cls, text)
        obj.closing = closing
        return obj


def closing_request_of(response: AIMessage, instruction: HumanMessage) -> ClosingRequest | None:
    """The compaction call's provider-reported input, as the anchor of the segment it read.
    None when the provider reported no readable usage."""
    from meiva_harness.messages.token_estimate import estimate_message_tokens

    usage = usage_of(response)
    if isinstance(usage, Unpriced):
        return None
    meta = response.response_metadata
    model = meta.get("model_name") or meta.get("model")
    return ClosingRequest(
        input_tokens=usage.tokens_in,
        extra_tokens=round(estimate_message_tokens(instruction)),
        model=model if isinstance(model, str) and model else None,
    )


# meiva:note
# The whole summary travels inside a `<context-summary>` envelope so the model reads where it
# ends without conflating MH compaction with MMH `<system_note>` events; the header inside it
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
