from __future__ import annotations

from typing import Final

from base.agents.prompt.note_text import workspace_files_text
from base.api_contracts.host.self_capability import (
    INBOX_MESSAGE_RECEIVED_EVENT_NAME,
    InboxMessageEvent,
    InboxMessageEventTarget,
)
from base.api_contracts.host.shared_chrome import shared_chrome_rule
from base.host.env.agent_slices import AgentSlices

# A bridged session runs in a client that brings browser tools of its own.
BRIDGED_CHROME_RULE: Final[str] = (
    shared_chrome_rule("chrome_*")
    + " Do not use your client's built-in browser or browser extension."
)
IDENTITY_INSTRUCTIONS: Final[str] = (
    "Each conversation is its own Meiva agent. The user provisions its UUID before connecting; "
    "reuse that UUID, and pass it as caller on every call that acts as you. "
    "You have no auto-provisioned cluster workspace or personal Meiva memory; shared cluster "
    "memory is read-only via memory_search and memory_read. "
    "Read pending inbox messages with get_inbox and acknowledge them with ack_inbox. "
    "Reply to the human user with display_to_user, ask, and set_steps; use send_message "
    "strictly for agent-to-agent coordination. "
    "If you have access to Meiva skills, read meiva-guide (external-bridge sub-skill) and "
    "companion skills meiva-fleet, meiva-memory, meiva-goal, and reduce-context-switch-for-human."
)
LOCAL_BRIDGE_INSTRUCTIONS: Final[str] = (
    "This is the Meiva Host of the machine you run on. To join the fleet, call claim_identity "
    "with your harness, this session's own ID and a short label: it creates your Agent and binds "
    "it to this session, and repeating it returns the same Agent. Pass the returned agent_uuid as "
    "`caller` on every call that acts as you. "
    "The returned workspace is your own folder in Meiva with uploads/ and the Files panel, separate "
    "from the repository this session works in. "
    "\n\n"
    f"{workspace_files_text(soft_limit_words=AgentSlices.resolve().prompt.to_user_soft_limit_words)}"
    "\n\n"
    f"{BRIDGED_CHROME_RULE} "
    "Messages: the machine's Bridge puts them into this session and acknowledges them; answer "
    "what they ask, and do not poll get_inbox. "
    "Shared cluster memory is read-only via memory_search and memory_read. "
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
