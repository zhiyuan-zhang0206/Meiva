# meiva:note
# The operator HTTP operations of the capability table: each row carries its strict request
# contract, wire action (when the operator-scoped/peer dispatch can name it), host-local route,
# placement rule and dispatch. `routes.py` mounts these rows instead of an action list.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal

from base.agents.to_user.host_workspace import HostWorkspaceRead
from base.api_contracts.status import HostUsageRequest
from base.api_contracts.web.attention import AttentionFocusIn
from base.api_contracts.web.schedules import (
    HostScheduleLogsQuery,
    HostScheduleRunsQuery,
    HostScheduleTarget,
)

from ...peer.chat_view import ChatViewSubmission
from ..callers import OperatorCaller
from .capability import OperatorOperations, ScheduleAction
from .contracts import (
    AgentSend,
    JSONAnswer,
    OperatorActivityQuery,
    OperatorAgentTarget,
    OperatorAnswerQuestions,
    OperatorAttachmentRequest,
    OperatorCommandsQuery,
    OperatorEmpty,
    OperatorHistory,
    OperatorLabel,
    OperatorLiveRosterQuery,
    OperatorSubmit,
    OperatorTimelineRequest,
    OperatorWorkspaceDocument,
)
from .table import (
    OperationBinding,
    OperatorAuthorize,
    operator_binding,
)

type _ViewAction = Literal[
    "set_chat_visibility", "advance_chat_seen", "mark_chat_unread", "clear_chat_unread"
]


def _chat_view_call(
    action: _ViewAction,
) -> Callable[
    [OperatorOperations, OperatorCaller, ChatViewSubmission, OperatorAuthorize | None],
    Awaitable[JSONAnswer],
]:
    async def call(
        service: OperatorOperations,
        caller: OperatorCaller,
        request: ChatViewSubmission,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        if request.command.action != action:
            raise ValueError("operator view change differs from its scoped action")
        return await service.operator_write_view(caller, request, authorize)

    return call


OPERATOR_ROSTER = OperationBinding(
    key="operator_roster",
    family="operator",
    description="List the cluster's operator roster rows, including archived and incomplete nodes.",
    operator=operator_binding(
        OperatorEmpty,
        call=OperatorOperations.operator_roster,
        placement="local",
        local_path="/roster",
    ),
)
OPERATOR_TIMELINE = OperationBinding(
    key="operator_timeline",
    family="operator",
    description="Read an Agent's Chat timeline page at its current placement.",
    operator=operator_binding(
        OperatorTimelineRequest,
        call=OperatorOperations.operator_timeline,
        placement="routed",
        action="timeline",
        local_path="/timeline",
        agent_addressed=True,
    ),
)
OPERATOR_SEND_MESSAGE = OperationBinding(
    key="operator_send_message",
    family="operator",
    description="Submit an operator chat message to an Agent at its current placement.",
    operator=operator_binding(
        OperatorSubmit,
        call=OperatorOperations.operator_send_message,
        placement="routed",
        action="send",
        local_path="/inbox",
        agent_addressed=True,
    ),
)
OPERATOR_ACTIVITY = OperationBinding(
    key="operator_activity",
    family="operator",
    description="Read one Agent's activity and usage summary at its current placement.",
    operator=operator_binding(
        OperatorActivityQuery,
        call=OperatorOperations.operator_activity,
        placement="routed",
        action="activity",
        local_path="/activity",
        agent_addressed=True,
    ),
)
OPERATOR_HISTORY = OperationBinding(
    key="operator_history",
    family="operator",
    description="Read one Agent's imported publication history.",
    operator=operator_binding(
        OperatorHistory,
        call=OperatorOperations.operator_history,
        placement="local",
        local_path="/history",
        agent_addressed=True,
    ),
)
OPERATOR_QUESTIONS = OperationBinding(
    key="operator_questions",
    family="operator",
    description="Read an Agent's open user questions at its current placement.",
    operator=operator_binding(
        OperatorAgentTarget,
        call=OperatorOperations.operator_questions,
        placement="current",
        action="questions",
        local_path="/questions",
        agent_addressed=True,
    ),
)
OPERATOR_ANSWER_QUESTIONS = OperationBinding(
    key="operator_answer_questions",
    family="operator",
    description="Answer or skip an Agent's open user questions at its current placement.",
    operator=operator_binding(
        OperatorAnswerQuestions,
        call=OperatorOperations.operator_answer_questions,
        placement="current",
        action="answer_questions",
        local_path="/answer_questions",
        agent_addressed=True,
    ),
)
OPERATOR_STEPS = OperationBinding(
    key="operator_steps",
    family="operator",
    description="Read one Agent's visible steps checklist at its current placement.",
    operator=operator_binding(
        OperatorAgentTarget,
        call=OperatorOperations.operator_steps,
        placement="current",
        action="steps",
        local_path="/steps",
        agent_addressed=True,
    ),
)
OPERATOR_LABEL = OperationBinding(
    key="operator_label",
    family="operator",
    description="Set or clear one Agent's operator label at its current placement.",
    operator=operator_binding(
        OperatorLabel,
        call=OperatorOperations.operator_label,
        placement="current",
        action="label",
        local_path="/label",
        agent_addressed=True,
    ),
)
OPERATOR_WORKSPACE_DOCUMENT = OperationBinding(
    key="operator_workspace_document",
    family="operator",
    description="Read an Agent's rendered workspace document.",
    operator=operator_binding(
        OperatorWorkspaceDocument,
        call=OperatorOperations.operator_workspace_document,
        placement="scoped",
        action="workspace_document",
        agent_addressed=True,
    ),
)
OPERATOR_WORKSPACE_FILES = OperationBinding(
    key="operator_workspace_files",
    family="operator",
    description="List or read files inside an Agent's workspace.",
    operator=operator_binding(
        HostWorkspaceRead,
        call=OperatorOperations.operator_workspace_files,
        placement="scoped",
        action="workspace_files",
        agent_addressed=True,
    ),
)
OPERATOR_ATTACHMENT = OperationBinding(
    key="operator_attachment",
    family="operator",
    description="Stage, read, discard or chat-send one Agent attachment.",
    operator=operator_binding(
        OperatorAttachmentRequest,
        call=OperatorOperations.operator_attachment,
        placement="scoped",
        action="attachment",
        agent_addressed=True,
    ),
)
OPERATOR_COMMANDS = OperationBinding(
    key="operator_commands",
    family="operator",
    description="List the slash commands one Agent or the host accepts.",
    operator=operator_binding(
        OperatorCommandsQuery,
        call=OperatorOperations.operator_commands,
        placement="local",
        action="commands",
        local_path="/commands",
        agent_addressed=True,
    ),
)
OPERATOR_SET_CHAT_VISIBILITY = OperationBinding(
    key="operator_set_chat_visibility",
    family="operator",
    description="Hide or show one Agent in the operator Chat list.",
    operator=operator_binding(
        ChatViewSubmission,
        call=_chat_view_call("set_chat_visibility"),
        placement="scoped",
        action="set_chat_visibility",
        agent_addressed=True,
    ),
)
OPERATOR_ADVANCE_CHAT_SEEN = OperationBinding(
    key="operator_advance_chat_seen",
    family="operator",
    description="Advance one Agent's Chat seen position.",
    operator=operator_binding(
        ChatViewSubmission,
        call=_chat_view_call("advance_chat_seen"),
        placement="scoped",
        action="advance_chat_seen",
        agent_addressed=True,
    ),
)
OPERATOR_MARK_CHAT_UNREAD = OperationBinding(
    key="operator_mark_chat_unread",
    family="operator",
    description="Mark one Agent's Chat as manually unread.",
    operator=operator_binding(
        ChatViewSubmission,
        call=_chat_view_call("mark_chat_unread"),
        placement="scoped",
        action="mark_chat_unread",
        agent_addressed=True,
    ),
)
OPERATOR_CLEAR_CHAT_UNREAD = OperationBinding(
    key="operator_clear_chat_unread",
    family="operator",
    description="Clear one Agent's manual unread mark.",
    operator=operator_binding(
        ChatViewSubmission,
        call=_chat_view_call("clear_chat_unread"),
        placement="scoped",
        action="clear_chat_unread",
        agent_addressed=True,
    ),
)
OPERATOR_LOCAL_SEND = OperationBinding(
    key="operator_local_send",
    family="operator",
    description="Enqueue a local agent-to-agent chat message from one Agent to another.",
    operator=operator_binding(
        AgentSend,
        call=OperatorOperations.operator_local_send,
        placement="local",
        local_path="/send",
        agent_addressed=True,
        requires="delivery",
    ),
)
OPERATOR_LIVE_ROSTER = OperationBinding(
    key="operator_live_roster",
    family="operator",
    description="List the live operator Chat roster with optional focus on one Agent.",
    operator=operator_binding(
        OperatorLiveRosterQuery,
        call=OperatorOperations.operator_live_roster,
        placement="local",
        local_path="/operator-live-agents",
        requires="relay",
    ),
)
OPERATOR_ATTENTION_FOCUS = OperationBinding(
    key="operator_attention_focus",
    family="operator",
    description="Record which Agent the operator's browser tab is showing.",
    operator=operator_binding(
        AttentionFocusIn,
        call=OperatorOperations.operator_attention_focus,
        placement="local",
        local_path="/attention-focus",
    ),
)


def _schedule_target_call(
    action: ScheduleAction,
) -> Callable[
    [OperatorOperations, OperatorCaller, HostScheduleTarget, OperatorAuthorize | None],
    Awaitable[JSONAnswer],
]:
    async def call(
        service: OperatorOperations,
        caller: OperatorCaller,
        request: HostScheduleTarget,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await service.operator_host_schedule_target(action, caller, request, authorize)

    return call


OPERATOR_SCHEDULES_LIST = OperationBinding(
    key="operator_schedules_list",
    family="operator",
    description="List the cluster's host and Agent schedules.",
    operator=operator_binding(
        OperatorEmpty,
        call=OperatorOperations.operator_host_schedule_list,
        placement="local",
        local_path="/host-schedules",
    ),
)
OPERATOR_SCHEDULE_ITEM = OperationBinding(
    key="operator_schedule_item",
    family="operator",
    description="Read one schedule by host, scope, agent scope and id.",
    operator=operator_binding(
        HostScheduleTarget,
        call=_schedule_target_call("get"),
        placement="local",
        local_path="/host-schedules/item",
    ),
)
OPERATOR_SCHEDULE_START = OperationBinding(
    key="operator_schedule_start",
    family="operator",
    description="Enable one schedule at its host.",
    operator=operator_binding(
        HostScheduleTarget,
        call=_schedule_target_call("start"),
        placement="local",
        local_path="/host-schedules/start",
    ),
)
OPERATOR_SCHEDULE_STOP = OperationBinding(
    key="operator_schedule_stop",
    family="operator",
    description="Disable one schedule at its host.",
    operator=operator_binding(
        HostScheduleTarget,
        call=_schedule_target_call("stop"),
        placement="local",
        local_path="/host-schedules/stop",
    ),
)
OPERATOR_SCHEDULE_RUN_NOW = OperationBinding(
    key="operator_schedule_run_now",
    family="operator",
    description="Run one schedule once now without moving its next fire.",
    operator=operator_binding(
        HostScheduleTarget,
        call=_schedule_target_call("run_now"),
        placement="local",
        local_path="/host-schedules/run-now",
    ),
)
OPERATOR_SCHEDULE_DELETE = OperationBinding(
    key="operator_schedule_delete",
    family="operator",
    description="Delete one schedule at its host.",
    operator=operator_binding(
        HostScheduleTarget,
        call=_schedule_target_call("delete"),
        placement="local",
        local_path="/host-schedules/delete",
    ),
)
OPERATOR_SCHEDULE_RUNS = OperationBinding(
    key="operator_schedule_runs",
    family="operator",
    description="List the recent script runs of one schedule.",
    operator=operator_binding(
        HostScheduleRunsQuery,
        call=OperatorOperations.operator_host_schedule_runs,
        placement="local",
        local_path="/host-schedules/runs",
    ),
)
OPERATOR_SCHEDULE_LOGS = OperationBinding(
    key="operator_schedule_logs",
    family="operator",
    description="Read the log tail of one schedule's script run.",
    operator=operator_binding(
        HostScheduleLogsQuery,
        call=OperatorOperations.operator_host_schedule_logs,
        placement="local",
        local_path="/host-schedules/logs",
    ),
)
OPERATOR_STATUS = OperationBinding(
    key="operator_status",
    family="operator",
    description="Read the live host status snapshot.",
    operator=operator_binding(
        OperatorEmpty,
        call=OperatorOperations.operator_status,
        placement="local",
        local_path="/status",
    ),
)
OPERATOR_BALANCES = OperationBinding(
    key="operator_balances",
    family="operator",
    description="Read the cluster subscription balance snapshot.",
    operator=operator_binding(
        OperatorEmpty,
        call=OperatorOperations.operator_balances,
        placement="local",
        local_path="/balances",
    ),
)
OPERATOR_USAGE = OperationBinding(
    key="operator_usage",
    family="operator",
    description="Read the host usage window summary.",
    operator=operator_binding(
        HostUsageRequest,
        call=OperatorOperations.operator_usage,
        placement="local",
        local_path="/usage",
    ),
)

OPERATOR_BINDINGS: tuple[OperationBinding, ...] = (
    OPERATOR_ROSTER,
    OPERATOR_TIMELINE,
    OPERATOR_SEND_MESSAGE,
    OPERATOR_ACTIVITY,
    OPERATOR_HISTORY,
    OPERATOR_QUESTIONS,
    OPERATOR_ANSWER_QUESTIONS,
    OPERATOR_STEPS,
    OPERATOR_LABEL,
    OPERATOR_WORKSPACE_DOCUMENT,
    OPERATOR_WORKSPACE_FILES,
    OPERATOR_ATTACHMENT,
    OPERATOR_COMMANDS,
    OPERATOR_SET_CHAT_VISIBILITY,
    OPERATOR_ADVANCE_CHAT_SEEN,
    OPERATOR_MARK_CHAT_UNREAD,
    OPERATOR_CLEAR_CHAT_UNREAD,
    OPERATOR_LOCAL_SEND,
    OPERATOR_LIVE_ROSTER,
    OPERATOR_ATTENTION_FOCUS,
    OPERATOR_SCHEDULES_LIST,
    OPERATOR_SCHEDULE_ITEM,
    OPERATOR_SCHEDULE_START,
    OPERATOR_SCHEDULE_STOP,
    OPERATOR_SCHEDULE_RUN_NOW,
    OPERATOR_SCHEDULE_DELETE,
    OPERATOR_SCHEDULE_RUNS,
    OPERATOR_SCHEDULE_LOGS,
    OPERATOR_STATUS,
    OPERATOR_BALANCES,
    OPERATOR_USAGE,
)
