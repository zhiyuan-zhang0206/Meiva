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
    "register_agent is unavailable. "
    "You have no auto-provisioned cluster workspace or personal Meiva memory; shared cluster "
    "memory is read-only via memory_search and memory_read. "
    "Read pending inbox messages with get_inbox and acknowledge them with ack_inbox. "
    "Reply to the human user with display_to_user, ask, and set_steps; use send_message "
    "strictly for agent-to-agent coordination. "
    "If you have access to Meiva skills, read meiva-guide (external-bridge sub-skill) and "
    "companion skills meiva-fleet, meiva-memory, meiva-goal, and reduce-context-switch-for-human."
)
LOCAL_BRIDGE_INSTRUCTIONS: Final[str] = (
    "Use claim_identity with your Host grant to connect your selected native session, passing "
    "your pre-provisioned agent_uuid and a required non-empty label. "
    "Wait for the External Bridge daemon to confirm the binding before calling other tools. "
    "The Host provisions a dedicated Meiva workspace for you (returned as workspace by "
    "claim_identity) for Shared Context (to_user.md), uploads/, the Files panel, and optional "
    "personal memory, separate from whatever local project repository your IDE or CLI session "
    "is editing. Inbox messages are delivered by the Bridge daemon (get_inbox and ack_inbox are "
    "not exposed here). Shared cluster memory is read-only via memory_search and memory_read. "
    "Reply to the human user with display_to_user, ask, and set_steps; use send_message "
    "strictly for agent-to-agent coordination. "
    "Read meiva-guide (external-bridge sub-skill), meiva-fleet, meiva-memory, meiva-goal, and "
    "reduce-context-switch-for-human from your harness skills directory "
    "(~/.claude/skills, ~/.codex/skills, or ~/.gemini/config/skills)."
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
