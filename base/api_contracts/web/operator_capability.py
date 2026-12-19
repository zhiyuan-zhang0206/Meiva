# meiva:note
# The operator transport's action vocabulary: the one source for the wire action names
# Browser HTTP sends to the host-local operator routes and the operator relay forwards to a
# peer. The capability table owns each action's request contract, routing placement, principal
# rule and dispatch; the chat-view actions come from the shared live-chat contract.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from typing import Literal

from ..live_chat import ChatViewAction

type OperatorAction = (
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
        "reconcile",
        "settle",
        "configure",
        "activity",
        "commands",
        "label",
    ]
    | ChatViewAction
)

# The Browser HTTP engine actions: the single vocabulary `call_host` uses for the host-local
# routes, including the operator-scoped and host schedule/status rows of the capability table.
type HostLocalAction = Literal[
    "operator-scoped",
    "roster",
    "history",
    "commands",
    "operator-live-agents",
    "attention-focus",
    "host-schedules",
    "host-schedules/item",
    "host-schedules/start",
    "host-schedules/stop",
    "host-schedules/run-now",
    "host-schedules/delete",
    "host-schedules/runs",
    "host-schedules/logs",
    "status",
    "usage",
    "balances",
]
