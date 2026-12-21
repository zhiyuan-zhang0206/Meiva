# meiva:note
# Inspect generated assistant text and build the MMH reply-visibility correction.
# meiva:link base/agents/messages/docs/metadata-contracts.md


from datetime import datetime

from langchain_core.messages import AIMessage, HumanMessage

from base.agents.messages.reply_intent import (
    REPLY_VISIBILITY_CORRECTION,
    invalid_reply_text,
)
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.values import NoteTag
from base.host.boundary.json_values import is_object_dict
from meiva_harness.lm.content import message_content
from meiva_harness.lm.reasoning import to_canonical_reasoning
from meiva_harness.messages.kwargs import read_meiva_kwargs

from .message import harness_reminder_message


def has_invalid_reply_visibility(message: AIMessage) -> bool:
    kwargs = read_meiva_kwargs(message)
    if not kwargs.get("meiva_explicit_visibility") or kwargs.get("meiva_non_human_wake"):
        return False
    if message.tool_calls:
        return False
    content = to_canonical_reasoning(message_content(message))
    if isinstance(content, str):
        return invalid_reply_text(content)
    return any(
        is_object_dict(block)
        and block.get("type") == "text"
        and isinstance(text := block.get("text"), str)
        and invalid_reply_text(text)
        for block in content
    )


def reply_visibility_note(now: datetime, *, inputs: TimestampPolicy) -> HumanMessage:
    return harness_reminder_message(
        inputs=inputs,
        content=REPLY_VISIBILITY_CORRECTION,
        tag=NoteTag.REPLY_VISIBILITY,
        picked_up_at=now,
        created_at=now,
    )
