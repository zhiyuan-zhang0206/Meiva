from __future__ import annotations

from typing import Final

IDENTITY_INSTRUCTIONS: Final[str] = (
    "Each conversation is its own Meiva agent. The operator provisions its UUID before connecting; "
    "reuse that UUID, and pass it as caller on every call that acts as you. "
    "register_agent is unavailable."
)
MCP_EVENTS: Final[tuple[dict[str, object], ...]] = (
    {
        "name": "inbox.message_received",
        "description": (
            "A new message was delivered to the external agent's Meiva cluster inbox "
            "(from the user or another agent)."
        ),
        "delivery": ["webhook"],
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_uuid": {
                    "type": "string",
                    "description": "External agent UUID provisioned for this conversation.",
                }
            },
            "required": ["agent_uuid"],
            "additionalProperties": False,
        },
        "payloadSchema": {
            "type": "object",
            "properties": {
                "inbox_id": {"type": "integer"},
                "agent_uuid": {"type": "string"},
                "agent_alias": {"type": ["integer", "null"]},
                "from_principal": {"type": "string"},
                "from_alias": {"type": ["integer", "null"]},
                "content": {"type": "string"},
                "created_at": {"type": "string"},
                "delivery": {
                    "enum": ["steer", "queue"],
                    "description": (
                        "A steer row asks the client to process all pending rows in arrival "
                        "order at its next tool boundary; queue rows wait for its turn's end. "
                        "An idle agent starts one turn with its pending queue."
                    ),
                },
            },
            "required": [
                "inbox_id",
                "agent_uuid",
                "from_principal",
                "content",
                "created_at",
                "delivery",
            ],
            "additionalProperties": False,
        },
    },
)
