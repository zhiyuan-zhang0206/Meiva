# meiva:note
# The user HTTP operations of the capability table: each row carries its strict request
# contract, wire action (when the user-scoped/peer dispatch can name it), host-local route,
# placement rule and dispatch. `routes.py` mounts these rows instead of an action list.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal

from base.api_contracts.host.create_agent import CreateAgentSubmission
from base.api_contracts.host.status import HostUsageRequest
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    ChatViewSubmission,
)
from meiva_meta_harness.browser_http.contracts.attention import AttentionFocusIn
from meiva_meta_harness.browser_http.contracts.fleet_activity import FleetActivityQuery
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleLogsQuery,
    HostScheduleRunsQuery,
    HostScheduleTarget,
)
from meiva_meta_harness.domain.to_user.host_workspace import HostWorkspaceRead

from ..callers import UserCaller
from .capability import ScheduleAction, UserOperations
from .contracts import (
    AgentSend,
    JSONAnswer,
    UserActivityQuery,
    UserAgentTarget,
    UserAnswerQuestions,
    UserAttachmentRequest,
    UserCommandsQuery,
    UserEmpty,
    UserFork,
    UserLabel,
    UserNest,
    UserSubmit,
    UserTimelinePage,
    UserWorkspaceDocument,
)
from .table import (
    OperationBinding,
    user_binding,
)

type _ViewAction = Literal[
    "set_chat_visibility", "advance_chat_seen", "mark_chat_unread", "clear_chat_unread"
]


def _chat_view_call(
    action: _ViewAction,
) -> Callable[
    [UserOperations, UserCaller, ChatViewSubmission],
    Awaitable[JSONAnswer],
]:
    async def call(
        service: UserOperations,
        caller: UserCaller,
        request: ChatViewSubmission,
    ) -> JSONAnswer:
        if request.command.action != action:
            raise ValueError("user view change differs from its scoped action")
        return await service.user_write_view(caller, request)

    return call


USER_ROSTER = OperationBinding(
    key="user_roster",
    family="user",
    description="List the cluster's user roster rows, including archived and incomplete nodes.",
    user=user_binding(
        UserEmpty,
        call=UserOperations.user_roster,
        placement="local",
        local_path="/roster",
    ),
)
USER_CREATE_AGENT_OPTIONS = OperationBinding(
    key="user_create_agent_options",
    family="user",
    description="List enrolled hosts with launchable harnesses, models, and effort options.",
    user=user_binding(
        UserEmpty,
        call=UserOperations.user_create_agent_options,
        placement="local",
        local_path="/create-agent-options",
    ),
)
USER_CREATE_AGENT = OperationBinding(
    key="user_create_agent",
    family="user",
    description="Create a new top-level user Agent on the chosen host.",
    user=user_binding(
        CreateAgentSubmission,
        call=UserOperations.user_create_agent,
        placement="local",
        local_path="/create-agent",
    ),
)
USER_TIMELINE = OperationBinding(
    key="user_timeline",
    family="user",
    description="Read an Agent's Chat timeline page at its current placement.",
    user=user_binding(
        UserTimelinePage,
        call=UserOperations.user_timeline,
        placement="routed",
        action="timeline",
        local_path="/timeline",
        local_request=UserTimelinePage,
    ),
)
USER_SEND_MESSAGE = OperationBinding(
    key="user_send_message",
    family="user",
    description="Submit a user chat message to an Agent at its current placement.",
    user=user_binding(
        UserSubmit,
        call=UserOperations.user_send_message,
        placement="routed",
        action="send",
        local_path="/inbox",
    ),
)
USER_ACTIVITY = OperationBinding(
    key="user_activity",
    family="user",
    description="Read one Agent's activity and usage summary at its current placement.",
    user=user_binding(
        UserActivityQuery,
        call=UserOperations.user_activity,
        placement="routed",
        action="activity",
        local_path="/activity",
    ),
)
USER_QUESTIONS = OperationBinding(
    key="user_questions",
    family="user",
    description="Read an Agent's open user questions at its current placement.",
    user=user_binding(
        UserAgentTarget,
        call=UserOperations.user_questions,
        placement="routed",
        action="questions",
        local_path="/questions",
    ),
)
USER_ANSWER_QUESTIONS = OperationBinding(
    key="user_answer_questions",
    family="user",
    description="Answer or skip an Agent's open user questions at its current placement.",
    user=user_binding(
        UserAnswerQuestions,
        call=UserOperations.user_answer_questions,
        placement="routed",
        action="answer_questions",
        local_path="/answer_questions",
    ),
)
USER_STEPS = OperationBinding(
    key="user_steps",
    family="user",
    description="Read one Agent's visible steps checklist at its current placement.",
    user=user_binding(
        UserAgentTarget,
        call=UserOperations.user_steps,
        placement="routed",
        action="steps",
        local_path="/steps",
    ),
)
USER_LABEL = OperationBinding(
    key="user_label",
    family="user",
    description="Set or clear one Agent's user label at its current placement.",
    user=user_binding(
        UserLabel,
        call=UserOperations.user_label,
        placement="routed",
        action="label",
        local_path="/label",
    ),
)
USER_NEST = OperationBinding(
    key="user_nest",
    family="user",
    description="Nest one Agent under another, or put it back where it was born.",
    user=user_binding(
        UserNest,
        call=UserOperations.user_nest,
        placement="routed",
        action="nest",
        local_path="/nest",
    ),
)
USER_FORK = OperationBinding(
    key="user_fork",
    family="user",
    description="Fork an Agent immediately when idle, or schedule the fork for turn end when running.",
    user=user_binding(
        UserFork,
        call=UserOperations.user_fork,
        placement="routed",
        action="fork",
        local_path="/fork",
    ),
)
USER_WORKSPACE_DOCUMENT = OperationBinding(
    key="user_workspace_document",
    family="user",
    description="Read an Agent's rendered workspace document.",
    user=user_binding(
        UserWorkspaceDocument,
        call=UserOperations.user_workspace_document,
        placement="scoped",
        action="workspace_document",
    ),
)
USER_WORKSPACE_FILES = OperationBinding(
    key="user_workspace_files",
    family="user",
    description="List or read files inside an Agent's workspace.",
    user=user_binding(
        HostWorkspaceRead,
        call=UserOperations.user_workspace_files,
        placement="scoped",
        action="workspace_files",
    ),
)
USER_ATTACHMENT = OperationBinding(
    key="user_attachment",
    family="user",
    description="Stage, read, discard or chat-send one Agent attachment.",
    user=user_binding(
        UserAttachmentRequest,
        call=UserOperations.user_attachment,
        placement="scoped",
        action="attachment",
    ),
)
USER_SLASH_COMMANDS = OperationBinding(
    key="user_slash_commands",
    family="user",
    description="List the slash commands one Agent or the host accepts.",
    user=user_binding(
        UserCommandsQuery,
        call=UserOperations.user_slash_commands,
        placement="routed",
        action="commands",
        local_path="/commands",
    ),
)
USER_SET_CHAT_VISIBILITY = OperationBinding(
    key="user_set_chat_visibility",
    family="user",
    description="Hide or show one Agent in the user Chat list.",
    user=user_binding(
        ChatViewSubmission,
        call=_chat_view_call("set_chat_visibility"),
        placement="scoped",
        action="set_chat_visibility",
    ),
)
USER_ADVANCE_CHAT_SEEN = OperationBinding(
    key="user_advance_chat_seen",
    family="user",
    description="Advance one Agent's Chat seen position.",
    user=user_binding(
        ChatViewSubmission,
        call=_chat_view_call("advance_chat_seen"),
        placement="scoped",
        action="advance_chat_seen",
    ),
)
USER_MARK_CHAT_UNREAD = OperationBinding(
    key="user_mark_chat_unread",
    family="user",
    description="Mark one Agent's Chat as manually unread.",
    user=user_binding(
        ChatViewSubmission,
        call=_chat_view_call("mark_chat_unread"),
        placement="scoped",
        action="mark_chat_unread",
    ),
)
USER_CLEAR_CHAT_UNREAD = OperationBinding(
    key="user_clear_chat_unread",
    family="user",
    description="Clear one Agent's manual unread mark.",
    user=user_binding(
        ChatViewSubmission,
        call=_chat_view_call("clear_chat_unread"),
        placement="scoped",
        action="clear_chat_unread",
    ),
)
USER_LOCAL_SEND = OperationBinding(
    key="user_local_send",
    family="user",
    description="Enqueue a local agent-to-agent chat message from one Agent to another.",
    user=user_binding(
        AgentSend,
        call=UserOperations.user_local_send,
        placement="local",
        local_path="/send",
        requires="delivery",
    ),
)
USER_ATTENTION_FOCUS = OperationBinding(
    key="user_attention_focus",
    family="user",
    description="Record which Agent the user's browser tab is showing.",
    user=user_binding(
        AttentionFocusIn,
        call=UserOperations.user_attention_focus,
        placement="local",
        local_path="/attention-focus",
    ),
)


def _schedule_target_call(
    action: ScheduleAction,
) -> Callable[
    [UserOperations, UserCaller, HostScheduleTarget],
    Awaitable[JSONAnswer],
]:
    async def call(
        service: UserOperations,
        caller: UserCaller,
        request: HostScheduleTarget,
    ) -> JSONAnswer:
        return await service.user_host_schedule_target(action, caller, request)

    return call


USER_SCHEDULES_LIST = OperationBinding(
    key="user_schedules_list",
    family="user",
    description="List the cluster's host and Agent schedules.",
    user=user_binding(
        UserEmpty,
        call=UserOperations.user_host_schedule_list,
        placement="local",
        local_path="/host-schedules",
    ),
)
USER_SCHEDULE_ITEM = OperationBinding(
    key="user_schedule_item",
    family="user",
    description="Read one schedule by host, scope, agent scope and id.",
    user=user_binding(
        HostScheduleTarget,
        call=_schedule_target_call("get"),
        placement="local",
        local_path="/host-schedules/item",
    ),
)
USER_SCHEDULE_START = OperationBinding(
    key="user_schedule_start",
    family="user",
    description="Enable one schedule at its host.",
    user=user_binding(
        HostScheduleTarget,
        call=_schedule_target_call("start"),
        placement="local",
        local_path="/host-schedules/start",
    ),
)
USER_SCHEDULE_STOP = OperationBinding(
    key="user_schedule_stop",
    family="user",
    description="Disable one schedule at its host.",
    user=user_binding(
        HostScheduleTarget,
        call=_schedule_target_call("stop"),
        placement="local",
        local_path="/host-schedules/stop",
    ),
)
USER_SCHEDULE_RUN_NOW = OperationBinding(
    key="user_schedule_run_now",
    family="user",
    description="Run one schedule once now without moving its next fire.",
    user=user_binding(
        HostScheduleTarget,
        call=_schedule_target_call("run_now"),
        placement="local",
        local_path="/host-schedules/run-now",
    ),
)
USER_SCHEDULE_DELETE = OperationBinding(
    key="user_schedule_delete",
    family="user",
    description="Delete one schedule at its host.",
    user=user_binding(
        HostScheduleTarget,
        call=_schedule_target_call("delete"),
        placement="local",
        local_path="/host-schedules/delete",
    ),
)
USER_SCHEDULE_RUNS = OperationBinding(
    key="user_schedule_runs",
    family="user",
    description="List the recent script runs of one schedule.",
    user=user_binding(
        HostScheduleRunsQuery,
        call=UserOperations.user_host_schedule_runs,
        placement="local",
        local_path="/host-schedules/runs",
    ),
)
USER_SCHEDULE_LOGS = OperationBinding(
    key="user_schedule_logs",
    family="user",
    description="Read the log tail of one schedule's script run.",
    user=user_binding(
        HostScheduleLogsQuery,
        call=UserOperations.user_host_schedule_logs,
        placement="local",
        local_path="/host-schedules/logs",
    ),
)
USER_FLEET_ACTIVITY = OperationBinding(
    key="user_fleet_activity",
    family="user",
    description="Read user messages, spawns, turns, usage, and failure samples across the cluster.",
    user=user_binding(
        FleetActivityQuery,
        call=UserOperations.user_fleet_activity,
        placement="local",
        local_path="/fleet-activity",
    ),
)
USER_BALANCES = OperationBinding(
    key="user_balances",
    family="user",
    description="Read the cluster subscription balance snapshot.",
    user=user_binding(
        UserEmpty,
        call=UserOperations.user_balances,
        placement="local",
        local_path="/balances",
    ),
)
USER_BALANCES_REFRESH = OperationBinding(
    key="user_balances_refresh",
    family="user",
    description="Request a cooldown-guarded refresh of the cluster subscription balances.",
    user=user_binding(
        UserEmpty,
        call=UserOperations.user_balances_refresh,
        placement="local",
        local_path="/balances/refresh",
    ),
)
USER_USAGE = OperationBinding(
    key="user_usage",
    family="user",
    description="Read the host usage window summary.",
    user=user_binding(
        HostUsageRequest,
        call=UserOperations.user_usage,
        placement="local",
        local_path="/usage",
    ),
)

USER_BINDINGS: tuple[OperationBinding, ...] = (
    USER_ROSTER,
    USER_CREATE_AGENT_OPTIONS,
    USER_CREATE_AGENT,
    USER_TIMELINE,
    USER_SEND_MESSAGE,
    USER_ACTIVITY,
    USER_QUESTIONS,
    USER_ANSWER_QUESTIONS,
    USER_STEPS,
    USER_LABEL,
    USER_NEST,
    USER_FORK,
    USER_WORKSPACE_DOCUMENT,
    USER_WORKSPACE_FILES,
    USER_ATTACHMENT,
    USER_SLASH_COMMANDS,
    USER_SET_CHAT_VISIBILITY,
    USER_ADVANCE_CHAT_SEEN,
    USER_MARK_CHAT_UNREAD,
    USER_CLEAR_CHAT_UNREAD,
    USER_LOCAL_SEND,
    USER_ATTENTION_FOCUS,
    USER_SCHEDULES_LIST,
    USER_SCHEDULE_ITEM,
    USER_SCHEDULE_START,
    USER_SCHEDULE_STOP,
    USER_SCHEDULE_RUN_NOW,
    USER_SCHEDULE_DELETE,
    USER_SCHEDULE_RUNS,
    USER_SCHEDULE_LOGS,
    USER_FLEET_ACTIVITY,
    USER_BALANCES,
    USER_BALANCES_REFRESH,
    USER_USAGE,
)
