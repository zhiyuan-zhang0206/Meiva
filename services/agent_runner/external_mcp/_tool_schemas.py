from __future__ import annotations

from typing import Final

from base.api_contracts.user_delivery import (
    MAX_AGENT_STEPS,
    MAX_STEP_BLOCKED_REASON_CHARS,
    MAX_STEP_TITLE_CHARS,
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
                    "description": (
                        "Optional external agent UUID to monitor; defaults to the "
                        "connected account's bound external agent."
                    ),
                }
            },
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
            },
            "required": ["inbox_id", "agent_uuid", "from_principal", "content", "created_at"],
            "additionalProperties": False,
        },
    },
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
                "harness": {
                    "type": "string",
                    "enum": [
                        "antigravity",
                        "chatgpt",
                        "claude_code",
                        "claude_duet",
                        "codex",
                        "external_mcp",
                    ],
                    "default": "external_mcp",
                    "description": (
                        "External client harness identifier (e.g. antigravity, claude_code, "
                        "claude_duet, codex, chatgpt, or external_mcp)."
                    ),
                },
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
                "harness": {
                    "type": "string",
                    "description": (
                        "Filter by harness (e.g. meiva, antigravity, claude_code, "
                        "claude_duet, codex, chatgpt, external_mcp)."
                    ),
                },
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
            "Create a schedule on this host with trigger_kind ('at', 'cron', or 'every') "
            "that delivers a message to any agent of the cluster. target_agent accepts numeric "
            "alias or UUID string (failing with candidate UUIDs if a numeric alias is ambiguous). "
            "timezone is an IANA name and defaults to this host's system timezone."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "trigger_kind": {"type": "string", "enum": ["at", "cron", "every"]},
                "message": {"type": "string"},
                "target_agent": {"type": ["integer", "string"]},
                "run_at": {"type": "string"},
                "cron_expr": {"type": "string"},
                "interval_seconds": {"type": "integer", "minimum": 30},
                "timezone": {"type": "string"},
                "timeout_seconds": {"type": "integer", "minimum": 1, "default": 600},
                "description": {"type": "string"},
                "enabled": {"type": "boolean", "default": True},
            },
            "required": ["name", "trigger_kind", "message", "target_agent"],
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
    {
        "name": "report_runtime_state",
        "description": (
            "Report the calling external agent's current live runtime status ('online', 'running', "
            "or 'idling') and active harness-internal subagents to Meiva."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["online", "running", "idling"]},
                "subagents": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "external_id": {"type": "string", "minLength": 1, "maxLength": 128},
                            "label": {"type": "string", "maxLength": 256},
                            "status": {"type": "string", "enum": ["running", "idling"]},
                            "started_at": {"type": "string"},
                            "last_active_at": {"type": "string"},
                            "active_workers_count": {"type": "integer", "minimum": 0},
                        },
                        "required": ["external_id", "status"],
                        "additionalProperties": False,
                    },
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "set_steps",
        "description": (
            "Replace (or clear with []) the calling external agent's pinned user-facing progress "
            "checklist shown above the Meiva UI composer. Each item has title, status "
            "('pending', 'in_progress', 'done', 'blocked', 'skipped'), and blocked_reason "
            "(required iff status is 'blocked'). Update only at stage transitions, replans, "
            "completion, or external waits. Strictly distinct from report_work_steps, which "
            "uploads execution work-block trace items."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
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
                                "enum": ["pending", "in_progress", "done", "blocked", "skipped"],
                            },
                            "blocked_reason": {
                                "type": ["string", "null"],
                                "maxLength": MAX_STEP_BLOCKED_REASON_CHARS,
                            },
                        },
                        "required": ["title", "status"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["steps"],
            "additionalProperties": False,
        },
    },
)
