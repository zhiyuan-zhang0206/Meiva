from __future__ import annotations

from typing import Final

SUPPORTED_EVENT_TYPES: Final[tuple[str, ...]] = (
    "inbox_message",
    "agent_reply",
    "agent_status",
)

TOOLS: Final[tuple[dict[str, object], ...]] = (
    {
        "name": "claim_identity",
        "description": (
            "Claim or refresh a stable cluster identity (smallest unused positive alias >= 1 + UUID) "
            "for this external agent and bind it to the caller's MCP session / OAuth identity. "
            "Requires a non-empty human-readable role label."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "client_name": {"type": "string"},
                "label": {"type": "string", "minLength": 1},
                "harness": {"type": "string"},
            },
            "required": ["client_name", "label"],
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
                "label": {"type": "string"},
            },
            "required": ["label"],
        },
    },
    {
        "name": "get_inbox",
        "description": "Read messages delivered to the calling external agent's cluster inbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "unread_only": {"type": "boolean", "default": True},
                "after_id": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "ack_inbox",
        "description": "Acknowledge processed external inbox message IDs for the calling agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "inbox_ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["inbox_ids"],
        },
    },
    {
        "name": "display_to_user",
        "description": (
            "Durable presentation from the calling external agent to the human user inside the Meiva UI "
            "(tracked in DB with unread state). Strictly independent of send_message (which is agent-to-agent). "
            "Use this to deliver updates or final answers to the human user, optionally with composer "
            "suggestions, an inbox_id being answered, or an idempotency operation_key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "suggestions": {"type": "array", "items": {"type": "string"}},
                "inbox_id": {"type": "integer"},
                "operation_key": {"type": "string"},
            },
            "required": ["content"],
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
            "required": ["questions"],
        },
    },
    {
        "name": "close_question",
        "description": "Withdraw an open unanswered question previously asked via ask.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question_id": {"type": "integer"},
            },
            "required": ["question_id"],
        },
    },
    {
        "name": "list_open_questions",
        "description": "Inspect currently unanswered open questions for the calling external agent.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "list_agents",
        "description": (
            "List cluster agents and registered external agents across hosts with optional "
            "filtering and cursor pagination. Returns {agents, next_cursor, total}."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "display_to_user": {"type": "boolean"},
                "query": {"type": "string", "maxLength": 200},
                "kind": {"type": "string", "enum": ["cluster", "external"]},
                "host": {"type": "string"},
                "harness": {"type": "string"},
                "status": {"type": "string"},
                "before_alias": {"type": "integer", "minimum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
            },
        },
    },
    {
        "name": "get_status",
        "description": (
            "Read status of a cluster or external agent by numeric alias or UUID string. "
            "If a numeric alias matches multiple agents, fails with candidate UUIDs so you can address by UUID."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"agent": {"type": ["integer", "string"]}},
            "required": ["agent"],
        },
    },
    {
        "name": "get_last_message",
        "description": (
            "Read the latest reply/message from a cluster or external agent by numeric alias or UUID string. "
            "If a numeric alias matches multiple agents, fails with candidate UUIDs so you can address by UUID."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"agent": {"type": ["integer", "string"]}},
            "required": ["agent"],
        },
    },
    {
        "name": "send_message",
        "description": (
            "Send an agent-to-agent message to any cluster or external agent by numeric alias or UUID string. "
            "If a numeric alias matches multiple agents, fails with candidate UUIDs so you can address by UUID. "
            "Strictly for inter-agent communication; do NOT use this to talk to the human user "
            "(use display_to_user or ask instead)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": ["integer", "string"]},
                "content": {"type": "string"},
                "operation_key": {"type": "string"},
            },
            "required": ["to", "content"],
        },
    },
    {
        "name": "spawn_agent",
        "description": (
            "Spawn a new worker agent (or fork from an existing agent) across any configured "
            "harness (meiva, claude_code, codex, antigravity)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {"type": "string"},
                "harness": {"type": "string"},
                "prompt": {"type": "string"},
                "label": {"type": "string"},
                "reasoning_effort": {"type": "string"},
                "machine": {"type": "string"},
                "display_to_user": {"type": "boolean", "default": False},
                "operation_key": {"type": "string"},
                "fork_from": {"type": ["integer", "string"]},
            },
            "required": ["model"],
        },
    },
    {
        "name": "interrupt_agent",
        "description": (
            "Interrupt the current running turn of a cluster agent by numeric alias or UUID string, "
            "optionally delivering a message explaining why the turn was interrupted. "
            "Fails with candidate UUIDs if a numeric alias matches multiple agents."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": ["integer", "string"]},
                "message": {"type": "string"},
                "operation_key": {"type": "string"},
            },
            "required": ["agent"],
        },
    },
    {
        "name": "list_machines",
        "description": (
            "List registered hosts/machines available in the cluster for choosing spawn_agent "
            "placement and inspecting cluster health."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_schedules",
        "description": "List all cluster schedules, including completed, cancelled, and disabled rows.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_schedule",
        "description": "Get details of a single schedule by ID.",
        "inputSchema": {
            "type": "object",
            "properties": {"schedule_id": {"type": "integer"}},
            "required": ["schedule_id"],
        },
    },
    {
        "name": "create_schedule",
        "description": (
            "Create a declarative cluster schedule with trigger_kind ('at', 'cron', or 'every') "
            "and exactly one payload (message or script). target_agent and owner_agent accept numeric "
            "alias or UUID string (failing with candidate UUIDs if a numeric alias is ambiguous)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "trigger_kind": {"type": "string", "enum": ["at", "cron", "every"]},
                "message": {"type": "string"},
                "script": {"type": "string"},
                "target_agent": {"type": ["integer", "string"]},
                "run_at": {"type": "string"},
                "cron_expr": {"type": "string"},
                "interval_seconds": {"type": "integer", "minimum": 30},
                "timezone": {"type": "string"},
                "timeout_seconds": {"type": "integer", "minimum": 1, "default": 600},
                "description": {"type": "string"},
                "enabled": {"type": "boolean", "default": True},
                "machine": {"type": "string"},
                "owner_agent": {"type": ["integer", "string"]},
            },
            "required": ["name", "trigger_kind"],
        },
    },
    {
        "name": "manage_schedule",
        "description": "Manage a schedule lifecycle: enable, disable, cancel, or run_now.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "schedule_id": {"type": "integer"},
                "action": {
                    "type": "string",
                    "enum": ["enable", "disable", "cancel", "run_now"],
                },
            },
            "required": ["schedule_id", "action"],
        },
    },
    {
        "name": "memory_search",
        "description": "Semantic search over the shared cluster memory vault.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "k": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_read",
        "description": "Read a note or file inside the shared cluster memory vault by relative path.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "minLength": 1}},
            "required": ["path"],
        },
    },
    {
        "name": "subscribe_events",
        "description": (
            "Subscribe the calling external agent to events (inbox_message, agent_reply, agent_status) "
            "over sse, webhook, or poll delivery."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_types": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(SUPPORTED_EVENT_TYPES)},
                },
                "delivery_mode": {
                    "type": "string",
                    "enum": ["sse", "webhook", "poll"],
                    "default": "sse",
                },
                "webhook_url": {"type": "string"},
                "hmac_secret": {"type": "string"},
            },
        },
    },
    {
        "name": "unsubscribe_events",
        "description": "Cancel an active event subscription by subscription ID.",
        "inputSchema": {
            "type": "object",
            "properties": {"subscription_id": {"type": "string"}},
            "required": ["subscription_id"],
        },
    },
    {
        "name": "list_subscriptions",
        "description": "List active event subscriptions for the calling external agent.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "report_work_steps",
        "description": (
            "Report intermediate L2 work steps (thinking, tool calls, tool outputs) for the calling "
            "external agent turn so Meiva UI renders them inside collapsible Working blocks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "turn_key": {"type": "string"},
                "inbox_id": {"type": "integer", "minimum": 1},
                "display_id": {"type": "integer", "minimum": 1},
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "item_id": {"type": "string", "minLength": 1},
                            "kind": {
                                "type": "string",
                                "enum": ["agent_reasoning", "agent_code", "code_output"],
                            },
                            "payload": {"type": "string"},
                            "summary": {"type": "string"},
                            "source": {"type": "string"},
                            "created_at": {"type": "string"},
                            "started_at": {"type": "string"},
                            "ended_at": {"type": "string"},
                            "activity_pending": {"type": "boolean"},
                        },
                        "required": ["item_id", "kind"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["steps"],
        },
    },
)
