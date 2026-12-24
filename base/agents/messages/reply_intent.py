from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from base.api_contracts.conversation.user_delivery import UserDeliveryMode

DISPLAY_TO_USER = "MEIVA_DISPLAY_TO_USER"
HIDE_FROM_USER = "MEIVA_HIDE_FROM_USER"
REPLY_VISIBILITY_RULE = (
    f"Start each non-empty assistant text block with either {DISPLAY_TO_USER} or "
    f"{HIDE_FROM_USER} on its own first line, then write the body on the next line. "
    f"The visibility prefix is parsed only once at the very start of the message. "
    "Streamed text cannot be retracted or overwritten mid-message, so never output the prefix "
    "a second time inside the same message to revise or replace earlier text. "
    f"Text under {DISPLAY_TO_USER} is shown to the user directly in the main conversation. "
    f"Text under {HIDE_FROM_USER} is folded into Details, which the user can expand and read."
)
_REPLY_VISIBILITY_FAILURE = (
    "Your final reply to the user's message had a missing or invalid visibility prefix. "
    "That text was folded into Details."
)
REPLY_VISIBILITY_RESEND = (
    f"{_REPLY_VISIBILITY_FAILURE} If it was meant for the user, resend it "
    f"with {DISPLAY_TO_USER} on its own first line."
)
REPLY_INVISIBLE_RESEND = (
    "You ended the turn that answered the user's message without anything the user can see. "
    "Text between tool calls can reach MMH only as a rewritten summary, which is never shown as "
    "a reply. If the user should get an answer, send it now as your final message, with "
    f"{DISPLAY_TO_USER} on its own first line. If the user asked for no reply, send none."
)


def _strip_marker_separator(rest: str) -> str:
    idx = 0
    while idx < len(rest) and rest[idx] in (" ", "\t"):
        idx += 1
    if idx < len(rest) and rest[idx] == "\r":
        idx += 1
        if idx < len(rest) and rest[idx] == "\n":
            idx += 1
    elif idx < len(rest) and rest[idx] == "\n":
        idx += 1
    return rest[idx:]


def parse_reply_visibility(text: str) -> tuple[str, bool] | None:
    trimmed = text.lstrip()
    for marker, visible in ((DISPLAY_TO_USER, True), (HIDE_FROM_USER, False)):
        if trimmed.startswith(marker):
            body = _strip_marker_separator(trimmed[len(marker) :])
            return (body, visible) if body.strip() else ("", False)
    return None


def invalid_reply_text(text: str) -> bool:
    return bool(text.strip()) and parse_reply_visibility(text) is None


def visible_inline_content(content: str) -> str | None:
    """Resolve an explicit display body, including an optional reply visibility marker."""
    if not content.strip():
        return None
    visibility = parse_reply_visibility(content)
    if visibility is None:
        return content
    body, visible = visibility
    return body if visible else None


def _resolve_prefix_reply(text: str) -> tuple[str, bool] | None:
    parsed = parse_reply_visibility(text)
    if parsed is not None:
        return parsed
    trimmed = text.lstrip()
    if DISPLAY_TO_USER.startswith(trimmed) or HIDE_FROM_USER.startswith(trimmed):
        return "", False
    return None


# meiva:note
# Prefix-mode marker fragments keep their item identity with an empty payload.
# meiva:link base/agents/messages/docs/metadata-contracts.md
def resolve_agent_reply(
    text: str,
    *,
    non_human_wake: bool,
    explicit_visibility: bool = False,
    delivery_mode: str | None = None,
) -> tuple[str, bool]:
    if delivery_mode is not None:
        mode = UserDeliveryMode(delivery_mode)
        if mode is UserDeliveryMode.NAIVE:
            return text, bool(text.strip())
        return _resolve_prefix_reply(text) or (text, False)
    if explicit_visibility:
        return _resolve_prefix_reply(text) or (text, False)
    return text, not non_human_wake


# meiva:link base/agents/messages/docs/metadata-contracts.md
def normalize_last_message_text(text: str) -> str:
    explicit = parse_reply_visibility(text)
    if explicit is not None:
        return explicit[0]
    return text


@dataclass(frozen=True, slots=True)
class AssistantVisibility:
    """Stateless read-time classification of a raw assistant message payload."""

    display_text: str
    user_facing: bool


def evaluate_assistant_payload_visibility(
    payload: str,
    *,
    reply_mode: Literal["naive", "prefix", "bridge"] | None = None,
    non_human_wake: bool = False,
    explicit_visibility: bool = False,
    source: str | None = None,
) -> AssistantVisibility:
    """Classify a raw `assistant_message` payload without mutating stored text.

    External Bridge rows (`reply_mode == "bridge"`) bypass prefix filtering completely.
    Managed native-session unmatched rows (`source == "native"` without explicit mode or
    visibility policy) remain private. All other modes reuse `resolve_agent_reply`.
    """
    if reply_mode == "bridge":
        return AssistantVisibility(display_text=payload, user_facing=True)
    if source == "native" and reply_mode is None and not explicit_visibility:
        return AssistantVisibility(display_text=payload, user_facing=False)
    if reply_mode == "naive":
        return AssistantVisibility(display_text=payload, user_facing=bool(payload.strip()))
    if reply_mode == "prefix":
        display_text, visible = resolve_agent_reply(
            payload,
            non_human_wake=non_human_wake,
            explicit_visibility=explicit_visibility,
            delivery_mode="prefix",
        )
        return AssistantVisibility(display_text=display_text, user_facing=visible)
    display_text, visible = resolve_agent_reply(
        payload,
        non_human_wake=non_human_wake,
        explicit_visibility=explicit_visibility,
        delivery_mode=None,
    )
    return AssistantVisibility(display_text=display_text, user_facing=visible)
