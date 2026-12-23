from datetime import UTC, datetime

from langchain_core.messages import HumanMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from meiva_harness.agent.messages import (
    NoteTag,
    system_note_message,
)

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


def test_has_conversation_false_for_a_freshly_established_window() -> None:
    from langchain_core.messages import AnyMessage, SystemMessage

    from meiva_harness.agent.messages import has_conversation

    head: list[AnyMessage] = [
        SystemMessage(content="<prompt>"),
        system_note_message(
            content="your id",
            tag=NoteTag.AGENT_ID,
            picked_up_at=_PICKED_UP_AT,
            inputs=TimestampPolicy.off(),
        ),
        system_note_message(
            content="the index",
            tag=NoteTag.MEMORY,
            picked_up_at=_PICKED_UP_AT,
            inputs=TimestampPolicy.off(),
        ),
        system_note_message(
            content="your memory",
            tag=NoteTag.AGENT_MEMORY,
            picked_up_at=_PICKED_UP_AT,
            inputs=TimestampPolicy.off(),
        ),
    ]
    assert has_conversation(head) is False


def test_has_conversation_true_for_a_post_compact_summary() -> None:
    from langchain_core.messages import AnyMessage, SystemMessage

    from meiva_harness.agent.messages import NoteTag, has_conversation, system_note_message

    msgs: list[AnyMessage] = [
        SystemMessage(content="<prompt>"),
        system_note_message(
            content="your id",
            tag=NoteTag.AGENT_ID,
            picked_up_at=_PICKED_UP_AT,
            inputs=TimestampPolicy.off(),
        ),
        HumanMessage(
            content="<context-summary>\nYour context was just compacted. ...\n</context-summary>"
        ),
    ]
    assert has_conversation(msgs) is True
