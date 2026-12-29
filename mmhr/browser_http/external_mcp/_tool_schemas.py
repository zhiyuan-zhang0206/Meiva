from __future__ import annotations

from typing import Final

from base.agents.prompt.note_text import workspace_files_text
from base.api_contracts.host.capabilities.agent.self_capability import (
    INBOX_MESSAGE_RECEIVED_EVENT_NAME,
    InboxMessageEvent,
    InboxMessageEventTarget,
)
from base.api_contracts.host.desktop.desktop_mcp import DesktopMcpService
from base.api_contracts.host.desktop.shared_chrome import shared_chrome_rule
from base.api_contracts.host.desktop.shared_computer import shared_computer_rule
from base.host.env.agent_slices import AgentSlices

BRIDGED_DESKTOP_RULES: Final[dict[DesktopMcpService, str]] = {
    "chrome": shared_chrome_rule("chrome_*")
    + " Do not use your client's built-in browser or browser extension.",
    "computer": shared_computer_rule("computer_*"),
}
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
# Claude Code truncates the complete instructions, including desktop tools, at 2048 characters.
LOCAL_BRIDGE_INSTRUCTIONS: Final[str] = (
    "Call claim_identity with your harness, this session's ID and a short label to join Meiva. "
    "Repeat claims return the same Agent. Pass its agent_uuid as `caller` when acting as it. "
    "Its workspace contains uploads/ and the Files panel, separate from your repository.\n\n"
    f"{workspace_files_text(soft_limit_words=AgentSlices.resolve().prompt.to_user_soft_limit_words)}"
    "\n\nThe Bridge delivers and acknowledges messages. Answer them without polling get_inbox. "
    "Shared memory is read-only via memory_search and memory_read. "
    "Use display_to_user, ask and set_steps for the user, send_message only for Agents. "
    "Read meiva-guide (external-bridge), meiva-fleet, meiva-memory, meiva-goal and "
    "reduce-context-switch-for-human in your harness skills directory."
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
