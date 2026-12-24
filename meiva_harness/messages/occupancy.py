"""How full the context window is, from the provider's readings and an estimate where one is missing."""

from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage

from meiva_harness.messages.token_estimate import estimate_message_tokens


def last_input_tokens(messages: Sequence[BaseMessage]) -> int | None:
    """What the newest reply's call read: the provider's own count, or, when that reply came without
    one, the last count before it plus everything added since. None when no reply here has a count,
    as on a first turn or right after a compaction."""
    replies = [index for index, message in enumerate(messages) if isinstance(message, AIMessage)]
    for index in reversed(replies):
        message = messages[index]
        usage = message.usage_metadata if isinstance(message, AIMessage) else None
        if usage and usage["input_tokens"]:
            if index == replies[-1]:
                return usage["input_tokens"]
            added = _estimate(messages[index + 1 : replies[-1]])
            return usage["input_tokens"] + usage["output_tokens"] + added
    return None


def context_occupancy(messages: Sequence[BaseMessage]) -> int:
    """`last_input_tokens`, or an estimate of the whole window when no call has a count in it."""
    tokens = last_input_tokens(messages)
    return _estimate(messages) if tokens is None else tokens


def _estimate(messages: Sequence[BaseMessage]) -> int:
    return round(sum(map(estimate_message_tokens, messages)))
