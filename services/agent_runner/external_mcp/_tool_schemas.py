from __future__ import annotations

from typing import Final, get_args

from base.api_contracts.caller_identity import CALLER_AGENT_SCHEMA
from base.api_contracts.user_delivery import (
    MAX_AGENT_STEPS,
    MAX_STEP_GOAL_CHARS,
    MAX_STEP_TITLE_CHARS,
    StepStatus,
)

IDENTITY_INSTRUCTIONS: Final[str] = (
    "Each conversation is its own Meiva agent. If you already have its UUID, reuse it. "
    "New conversations call register_agent(label) once and remember the returned UUID. "
    "Use the conversation title as the label. Pass the UUID as caller on every call that acts as you."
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
                    "description": "External agent UUID returned by register_agent.",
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
                "delivery": {"enum": ["steer", "queue"]},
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

CALLER_TOOLS: Final[tuple[dict[str, object], ...]] = (
    {
        "name": "register_agent",
        "description": (
            "Register a new Meiva agent for this conversation and return its UUID, alias, and label. "
            "Returning conversations reuse their UUID."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "minLength": 1,
                    "description": "The conversation title.",
                },
            },
            "required": ["label"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_label",
        "description": (
            "Update the calling external agent's own role label in the cluster directory. "
            "Pass an empty string to clear the label."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": CALLER_AGENT_SCHEMA,
                "label": {"type": "string"},
            },
            "required": ["caller", "label"],
        },
    },
    {
        "name": "get_inbox",
        "description": (
            "Read the caller's inbox. Message content is human chat or an MMH system note "
            "whose first line identifies the input and sender."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": CALLER_AGENT_SCHEMA,
                "binding_id": {"type": "string"},
                "cascade_id": {"type": "string"},
                "unread_only": {"type": "boolean", "default": True},
                "after_id": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 50},
            },
            "required": ["caller"],
        },
    },
    {
        "name": "ack_inbox",
        "description": "Acknowledge processed external inbox message IDs for the calling agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": CALLER_AGENT_SCHEMA,
                "binding_id": {"type": "string"},
                "cascade_id": {"type": "string"},
                "inbox_ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["caller", "inbox_ids"],
        },
    },
    {
        "name": "display_to_user",
        "description": (
            "Durable presentation from the calling external agent to the human user inside the Meiva UI "
            "(tracked in DB with unread state). Strictly independent of send_message (which is agent-to-agent). "
            "Use this to deliver updates or final answers to the human user, optionally with composer "
            "suggestions, an inbox_id being answered, or an idempotency operation_key. "
            "A paired Antigravity caller can claim a proved final by supplying its native_key "
            "and the corresponding inbox_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": CALLER_AGENT_SCHEMA,
                "binding_id": {"type": "string"},
                "cascade_id": {"type": "string"},
                "native_key": {"type": "string"},
                "content": {"type": "string"},
                "suggestions": {"type": "array", "items": {"type": "string"}},
                "inbox_id": {"type": "integer"},
                "operation_key": {"type": "string"},
            },
            "required": ["caller", "content"],
        },
    },
    {
        "name": "ask",
        "description": (
            "Ask the human user one or more persistent structured questions inside the Meiva UI "
            "(text, single_select, or multi_select) without ending your turn. Questions remain open "
            "until answered by the user or withdrawn with close_question."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": CALLER_AGENT_SCHEMA,
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "minLength": 1, "maxLength": 1000},
                            "content": {"type": "string", "maxLength": 100000},
                            "type": {
                                "type": "string",
                                "enum": ["text", "single_select", "multi_select"],
                                "default": "text",
                            },
                            "options": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 20,
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string", "minLength": 1},
                                        "label": {"type": "string", "minLength": 1},
                                        "description": {"type": "string", "minLength": 1},
                                    },
                                    "required": ["id", "label"],
                                    "additionalProperties": False,
                                },
                            },
                            "note_suggestion": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 2000,
                            },
                        },
                        "required": ["title"],
                        "additionalProperties": False,
                    },
                },
                "operation_key": {"type": "string"},
            },
            "required": ["caller", "questions"],
        },
    },
    {
        "name": "close_question",
        "description": "Withdraw an open unanswered question previously asked via ask.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": CALLER_AGENT_SCHEMA,
                "question_id": {"type": "integer"},
            },
            "required": ["caller", "question_id"],
        },
    },
    {
        "name": "list_open_questions",
        "description": "Inspect currently unanswered open questions for the calling external agent.",
        "inputSchema": {
            "type": "object",
            "properties": {"caller": CALLER_AGENT_SCHEMA},
            "required": ["caller"],
        },
    },
)

TOOLS: Final[tuple[dict[str, object], ...]] = (
    {
        "name": "set_steps",
        "description": (
            "Replace (or clear with []) the calling external agent's pinned user-facing steps "
            "checklist shown above the Meiva UI composer. Pass a concise goal sentence stating "
            "what the steps accomplish whenever steps is non-empty; clearing with [] takes no "
            "goal. Each item has title and status ('pending', 'in_progress', 'done', 'skipped'). "
            "Describe waits in the title. Update at stage transitions, replans, completion, or "
            "external waits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": CALLER_AGENT_SCHEMA,
                "goal": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_STEP_GOAL_CHARS,
                    "description": (
                        "Concise natural-language sentence stating what these steps accomplish. "
                        "Required when steps is non-empty; omit when clearing with []."
                    ),
                },
                "steps": {
                    "type": "array",
                    "maxItems": MAX_AGENT_STEPS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": MAX_STEP_TITLE_CHARS,
                            },
                            "status": {
                                "type": "string",
                                "enum": list(get_args(StepStatus)),
                            },
                        },
                        "required": ["title", "status"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["caller", "steps"],
            "allOf": [
                {
                    "if": {
                        "properties": {"steps": {"minItems": 1}},
                        "required": ["steps"],
                    },
                    "then": {"required": ["goal"]},
                    "else": {"not": {"required": ["goal"]}},
                }
            ],
            "additionalProperties": False,
        },
    },
)
