"""The recent conversation as one piece of text: the query both recall passes key on.

Passive memory recall searches the note pool with it and skill recall scores the skill
catalog against it, so the two judge the same window of the conversation. One owner keeps
them from drifting apart on what counts as the conversation and how much of it is read.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TypeGuard

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage

from base.agents.messages.kwargs import MeivaMsgType, read_meiva_kwargs
from base.lm.reasoning import content_blocks
from meiva.input_composer.recall.query import (
    QUERY_CHAR_CAP as QUERY_CHAR_CAP,
)
from meiva.input_composer.recall.query import (
    QUERY_MESSAGES as QUERY_MESSAGES,
)
from meiva.input_composer.recall.query import (
    recall_query,
)


def _is_object_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _message_text(msg: AnyMessage) -> str:
    """Best-effort plain text of a message's content (str or multimodal list)."""
    content: object = msg.content  # pyright: ignore[reportUnknownMemberType]
    if isinstance(content, str):
        return content
    if not _is_object_list(content):
        return ""
    parts: list[str] = []
    for block in content_blocks(content):
        if isinstance(block, dict) and isinstance(text := block.get("text"), str):
            parts.append(text)
    return " ".join(parts)


def build_conversation_query(messages: Collection[AnyMessage]) -> str:
    """Concatenate the last few genuine conversation messages into a query.

    Genuine = agent replies (AIMessage) and inbound chat (HumanMessage tagged
    `meiva_msg_type='inbound'`). Framework system-notes (heartbeat, lifecycle
    markers, and prior recall notes themselves) are excluded so the query
    reflects the conversation, not our own injections -- otherwise recall would
    feed on its own output.
    """
    return recall_query(
        _message_text(msg)
        for msg in reversed(list(messages))
        if isinstance(msg, AIMessage)
        or (
            isinstance(msg, HumanMessage)
            and read_meiva_kwargs(msg).get("meiva_msg_type") == MeivaMsgType.INBOUND
        )
    )
