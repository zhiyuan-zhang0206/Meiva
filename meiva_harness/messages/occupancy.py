"""How full the context window is, from the provider's readings and an estimate where one is missing."""

from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage

from base.lm.usage.reading import UsageReading
from meiva_harness.lm.usage_reading import usage_of
from meiva_harness.messages.token_estimate import estimate_message_tokens


def last_input_tokens(messages: Sequence[BaseMessage]) -> int | None:
    """What the newest reply's call read: the provider's own count, or, when that reply came without
    a readable one, the last count before it plus everything added since. None when no reply here has a count,
    as on a first turn or right after a compaction."""
    replies = [index for index, message in enumerate(messages) if isinstance(message, AIMessage)]
    for index in reversed(replies):
        message = messages[index]
        usage = usage_of(message) if isinstance(message, AIMessage) else None
        if isinstance(usage, UsageReading):
            if index == replies[-1]:
                return usage.tokens_in
            added = _estimate(messages[index + 1 : replies[-1]])
            return usage.tokens_in + usage.tokens_out + added
    return None


def context_occupancy(messages: Sequence[BaseMessage]) -> int:
    """`last_input_tokens`, or an estimate of the whole window when no call has a count in it."""
    tokens = last_input_tokens(messages)
    return _estimate(messages) if tokens is None else tokens


def _estimate(messages: Sequence[BaseMessage]) -> int:
    return round(sum(map(estimate_message_tokens, messages)))
