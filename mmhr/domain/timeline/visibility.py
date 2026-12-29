"""Pure read-time visibility classification over Timeline items."""

from __future__ import annotations

from base.agents.messages.reply_intent import (
    AssistantVisibility,
    evaluate_assistant_payload_visibility,
)
from base.api_contracts.conversation.timeline.timeline_v4 import TimelineItemKind, TimelineItemV4
from base.api_contracts.harness.values import TimelineItem


def evaluate_assistant_visibility(item: TimelineItemV4) -> AssistantVisibility:
    """Classify a `TimelineItemV4` row at read time using only raw payload and provenance."""
    if item.kind is not TimelineItemKind.ASSISTANT_MESSAGE:
        return AssistantVisibility(
            display_text=item.payload,
            user_facing=item.kind is TimelineItemKind.USER_MESSAGE,
        )
    return evaluate_assistant_payload_visibility(
        item.payload,
        reply_mode=item.meta.reply_mode,
        non_human_wake=bool(item.meta.non_human_wake),
        explicit_visibility=bool(item.meta.explicit_visibility),
        source=item.source,
    )


def evaluate_item_visibility(item: TimelineItem) -> AssistantVisibility:
    """Classify a `TimelineItem` at read time using only raw payload and objective provenance."""
    if item.kind != "assistant_message":
        return AssistantVisibility(
            display_text=item.payload,
            user_facing=item.kind == "user_message",
        )
    return evaluate_assistant_payload_visibility(
        item.payload,
        reply_mode=item.reply_mode,
        non_human_wake=bool(item.non_human_wake),
        explicit_visibility=bool(item.explicit_visibility),
        source=item.source,
    )


__all__ = [
    "AssistantVisibility",
    "evaluate_assistant_payload_visibility",
    "evaluate_assistant_visibility",
    "evaluate_item_visibility",
]
