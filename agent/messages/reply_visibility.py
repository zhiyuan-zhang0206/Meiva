# meiva:note
# Inspect generated assistant text and build model-only visibility feedback.
# meiva:link base/agents/messages/docs/metadata-contracts.md


from datetime import datetime

from langchain_core.messages import AIMessage, HumanMessage

from agent.messages import system_note_message
from base.agents.messages.kwargs import NoteTag, read_meiva_kwargs
from base.agents.messages.reply_intent import (
    EMPTY_REPLY_CORRECTION,
    REPLY_VISIBILITY_CORRECTION,
    REPLY_VISIBILITY_RULE,
    parse_reply_visibility,
)
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.host.boundary.json_values import is_object_dict
from base.lm.content import message_content
from base.lm.reasoning import to_canonical_reasoning


def has_invalid_reply_visibility(message: AIMessage) -> bool:
    kwargs = read_meiva_kwargs(message)
    if not kwargs.get("meiva_explicit_visibility") or kwargs.get("meiva_non_human_wake"):
        return False
    if message.tool_calls:
        return False
    content = to_canonical_reasoning(message_content(message))
    if isinstance(content, str):
        return bool(content.strip()) and parse_reply_visibility(content) is None
    return any(
        is_object_dict(block)
        and block.get("type") == "text"
        and isinstance(text := block.get("text"), str)
        and bool(text.strip())
        and parse_reply_visibility(text) is None
        for block in content
    )


def reply_visibility_note(now: datetime, *, inputs: TimestampPolicy) -> HumanMessage:
    return system_note_message(
        inputs=inputs,
        content=REPLY_VISIBILITY_CORRECTION,
        tag=NoteTag.REPLY_VISIBILITY,
        picked_up_at=now,
        created_at=now,
    )


def empty_reply_note(
    now: datetime, *, inputs: TimestampPolicy, explicit_visibility: bool
) -> HumanMessage:
    content = (
        f"{EMPTY_REPLY_CORRECTION} {REPLY_VISIBILITY_RULE}"
        if explicit_visibility
        else EMPTY_REPLY_CORRECTION
    )
    return system_note_message(
        inputs=inputs,
        content=content,
        tag=NoteTag.REPLY_VISIBILITY,
        picked_up_at=now,
        created_at=now,
    )
