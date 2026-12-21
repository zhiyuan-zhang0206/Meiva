from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from base.api_contracts.conversation.user_delivery import UserDeliveryMode

# meiva:note
# Explicit user-reply header for background/non-human wakes. `USER_REPLY_PREFIX` is the canonical
# opening taught in the system prompt;
# `USER_REPLY_HEADER` is the exact colon-terminated token matched by both backend timeline
# projection and frontend SSE stream folding.
# meiva:link base/agents/messages/docs/metadata-contracts.md
USER_REPLY_HEADER = "Meiva agent to user:"
USER_REPLY_PREFIX = "Meiva agent to user: "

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
REPLY_VISIBILITY_CORRECTION = (
    f"{_REPLY_VISIBILITY_FAILURE} {REPLY_VISIBILITY_RULE} "
    "If it was meant for the user, resend it with the display prefix."
)
EMPTY_REPLY_CORRECTION = (
    "Your previous response had no text body (it was empty or whitespace-only, such as thinking "
    "without an answer). Provide a real response to the user's message."
)


def _strip_header_separator(rest: str) -> str:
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
            body = _strip_header_separator(trimmed[len(marker) :])
            return (body, visible) if body.strip() else ("", False)
    return None


def invalid_reply_text(text: str) -> bool:
    return bool(text.strip()) and parse_reply_visibility(text) is None


def _resolve_prefix_reply(text: str) -> tuple[str, bool] | None:
    parsed = parse_reply_visibility(text)
    if parsed is not None:
        return parsed
    trimmed = text.lstrip()
    if DISPLAY_TO_USER.startswith(trimmed) or HIDE_FROM_USER.startswith(trimmed):
        return "", False
    return None


# meiva:note
# Leading whitespace before the header is tolerated. Horizontal whitespace after the colon
# and at most one line break (`\r\n` or `\n`) are stripped so both `Meiva agent to user: Hello`
# and `Meiva agent to user:\nHello` render cleanly while preserving indentation on later lines.
# meiva:link base/agents/messages/docs/metadata-contracts.md
def strip_user_reply_prefix(text: str) -> tuple[bool, str]:
    trimmed = text.lstrip()
    if not trimmed.startswith(USER_REPLY_HEADER):
        return False, text
    return True, _strip_header_separator(trimmed[len(USER_REPLY_HEADER) :])


# meiva:note
# A legacy wake header with a blank body is an old stored shape and raises.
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
    matched, body = strip_user_reply_prefix(text)
    if matched:
        if not body.strip():
            raise ValueError(
                "legacy wake header 'Meiva agent to user:' has a blank body; "
                "the final migration rewrites it to the current visibility marker"
            )
        return body, True
    return text, not non_human_wake


# meiva:link base/agents/messages/docs/metadata-contracts.md
def normalize_last_message_text(text: str) -> str:
    explicit = parse_reply_visibility(text)
    if explicit is not None:
        return explicit[0]
    matched, body = strip_user_reply_prefix(text)
    if not matched:
        return text
    return body if body.strip() else ""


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
