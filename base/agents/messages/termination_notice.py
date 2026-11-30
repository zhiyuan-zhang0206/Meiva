from __future__ import annotations

from base.agents.messages.lifecycle_text import by_who
from base.host.boundary.json_values import is_object_dict

TERMINATION_MESSAGE_PAYLOAD_KEY = "termination_message"


def termination_message_of(content: str | None, payload: object) -> str | None:
    cleaned = content.strip() if content else ""
    if cleaned:
        return cleaned
    if not is_object_dict(payload):
        return None
    raw = payload.get(TERMINATION_MESSAGE_PAYLOAD_KEY)
    if not isinstance(raw, str):
        return None
    payload_cleaned = raw.strip()
    return payload_cleaned or None


def terminate_accepted_text(source: str, message: str | None = None) -> str:
    head = f"Termination was accepted from {by_who(source)}"
    cleaned = message.strip() if message else ""
    return f"{head}: {cleaned}" if cleaned else head
