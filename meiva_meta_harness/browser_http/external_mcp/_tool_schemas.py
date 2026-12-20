from __future__ import annotations

from typing import Final

from base.api_contracts.host.self_capability import (
    INBOX_MESSAGE_RECEIVED_EVENT_NAME,
    InboxMessageEvent,
    InboxMessageEventTarget,
)

IDENTITY_INSTRUCTIONS: Final[str] = (
    "Each conversation is its own Meiva agent. The user provisions its UUID before connecting; "
    "reuse that UUID, and pass it as caller on every call that acts as you. "
    "register_agent is unavailable."
)
MCP_EVENTS: Final[tuple[dict[str, object], ...]] = (
    {
        "name": INBOX_MESSAGE_RECEIVED_EVENT_NAME,
        "description": (
            "A new message was delivered to the external agent's Meiva cluster inbox "
            "(from the user or another agent)."
        ),
        "delivery": ["webhook"],
        "inputSchema": InboxMessageEventTarget.model_json_schema(),
        "payloadSchema": InboxMessageEvent.model_json_schema(mode="serialization"),
    },
)
