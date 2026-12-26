# meiva:note
# The user transport's action vocabulary: the one source for the wire action names
# Browser HTTP sends to the host-local user routes and the user relay forwards to a
# peer. The capability table owns each action's request contract, routing placement, principal
# rule and dispatch; the chat-view actions come from the shared live-chat contract.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from typing import Literal

from base.api_contracts.conversation.live_chat import ChatViewAction

type UserAction = (
    Literal[
        "timeline",
        "send",
        "cancel",
        "workspace_document",
        "workspace_files",
        "attachment",
        "questions",
        "answer_questions",
        "steps",
        "configure",
        "activity",
        "commands",
        "label",
        "nest",
        "fork",
    ]
    | ChatViewAction
)

# The Browser HTTP engine actions: the single vocabulary `call_host` uses for the host-local
# routes, including the user-scoped and host schedule/status rows of the capability table.
type HostLocalAction = Literal[
    "user-scoped",
    "roster",
    "create-agent-options",
    "create-agent",
    "commands",
    "notifications",
    "attention-focus",
    "host-schedules",
    "host-schedules/item",
    "host-schedules/start",
    "host-schedules/stop",
    "host-schedules/run-now",
    "host-schedules/delete",
    "host-schedules/runs",
    "host-schedules/logs",
    "fleet-activity",
    "usage",
    "balances",
    "balances/refresh",
]
