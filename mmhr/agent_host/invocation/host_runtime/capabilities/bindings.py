# meiva:note
# The one operation table of `HostCapabilityService`: each row carries the operation's key,
# description, strict contract and dispatch for its SDK socket, MCP and/or user HTTP
# binding. The socket routes, the MCP connector and the host-local user routes mount the
# same rows, so a name, schema, principal rule or result cannot exist on one transport without
# the other's row.
# meiva:link mmhr/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from pydantic import BaseModel

from base.api_contracts.host.agents.agent_roster import AgentDirectoryPage, AgentDirectoryQuery
from base.api_contracts.host.capabilities.agent.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    GetLastMessageQuery,
    GetStatusQuery,
    HostListResult,
    InterruptAgentQuery,
    InterruptAgentResult,
    SendMessageQuery,
    SpawnAgentQuery,
    SpawnAgentResult,
)
from base.api_contracts.host.capabilities.agent.peer_capability import (
    ListMachinesQuery as HostInventoryQuery,
)
from base.api_contracts.host.capabilities.agent.self_capability import (
    AckInboxQuery,
    AskQuery,
    AskQuestionsResult,
    ClaimAliasQuery,
    ClaimAliasResult,
    CloseQuestionQuery,
    CloseQuestionResult,
    DisplayToUserQuery,
    DisplayToUserResult,
    GetInboxQuery,
    InboxAckResult,
    InboxPageResult,
    ListOpenQuestionsQuery,
    OpenQuestionsResult,
    SetLabelQuery,
    SetLabelResult,
    SetStepsQuery,
    StepsResult,
)
from base.api_contracts.host.capabilities.host_capability_wire import (
    AliasClaimed,
    ClaimAlias,
    CreateSchedule,
    ManageSchedule,
    MemorySearchRead,
    ScheduleWritten,
    SearchMemory,
    SendFromSchedule,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.directory import (
    AgentDirectoryRead,
    ReadAgentDirectory,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.peers import (
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import (
    ReadSelfTimeline,
    RestartQueued,
    RestartSelf,
    SelfTimelineRead,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SendDelivered,
    SendToAgent,
    SpawnAccepted,
    SpawnAgent,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    CallerIdentity,
    IdentifyCaller,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.model_usage import (
    ModelCallRecorded,
    RecordModelCall,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.questions import (
    AskUser,
    CloseUserQuestion,
    QuestionClosed,
    QuestionsAsked,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.schedules import (
    ReadScheduleDetails,
    ReadScheduleDirectory,
    ScheduleDirectoryRead,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.steps import (
    SetSteps,
    StepsUpdatedResult,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.requests import (
    AllocateShellSession,
    CompleteBackgroundShell,
    ListShellSessions,
    ReleaseShellSession,
    RenewShellSession,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.results import (
    BackgroundShellCompleted,
    ShellSessionAllocated,
    ShellSessionReleased,
    ShellSessionRenewed,
    ShellSessionsListed,
)
from base.api_contracts.host.capabilities.memory_search import (
    MemoryReadQuery,
    MemoryReadResult,
    MemorySearchQuery,
    MemorySearchResult,
)
from base.api_contracts.host.capabilities.schedule_capability import (
    CapabilityScheduleActionRow,
    CapabilityScheduleRow,
    CreateLocalScheduleQuery,
    CreateScheduleQuery,
    GetScheduleQuery,
    ListSchedulesQuery,
    ManageScheduleQuery,
    ScheduleListResult,
)
from mmhr.browser_http.external_mcp.protocol import McpTool, McpToolContext

from .callers import AgentCaller, DetachedShellCaller, ScheduleProcessCaller, admit_mcp_caller
from .handlers import (
    ack_inbox_mcp,
    allocate_shell_sdk,
    ask_mcp,
    ask_user_sdk,
    claim_alias_mcp,
    claim_alias_sdk,
    close_question_mcp,
    close_user_question_sdk,
    complete_background_shell_sdk,
    create_schedule_local_mcp,
    create_schedule_mcp,
    create_schedule_sdk,
    directory_mcp,
    directory_sdk,
    display_to_user_mcp,
    get_inbox_mcp,
    get_last_message_mcp,
    get_last_message_sdk,
    get_schedule_mcp,
    get_schedule_sdk,
    get_status_mcp,
    get_status_sdk,
    identity_sdk,
    interrupt_agent_mcp,
    interrupt_agent_sdk,
    list_hosts_mcp,
    list_open_questions_mcp,
    list_schedules_mcp,
    list_schedules_sdk,
    list_shells_sdk,
    manage_schedule_mcp,
    manage_schedule_sdk,
    read_memory_mcp,
    record_model_call_sdk,
    release_shell_sdk,
    renew_shell_sdk,
    restart_self_sdk,
    search_memory_mcp,
    search_memory_sdk,
    self_timeline_sdk,
    send_from_schedule_sdk,
    send_message_mcp,
    send_message_sdk,
    set_label_mcp,
    set_steps_mcp,
    set_steps_sdk,
    spawn_agent_mcp,
    spawn_agent_sdk,
)
from .service import HostCapabilityService
from .user.bindings import USER_BINDINGS
from .user.table import (
    AgentSdkBinding,
    McpBinding,
    OperationBinding,
    OperationTable,
    ScheduleSdkBinding,
    SdkBinding,
    ShellCompletionSdkBinding,
    mcp_binding,
    schedule_sdk_binding,
    sdk_binding,
)

__all__ = [
    "OPERATIONS",
    "AgentSdkBinding",
    "McpBinding",
    "OperationBinding",
    "OperationTable",
    "ScheduleSdkBinding",
    "SdkBinding",
    "ShellCompletionSdkBinding",
    "local_mcp_tools",
    "mcp_tools",
    "provider_tools",
]


type SdkCaller = AgentCaller | ScheduleProcessCaller | DetachedShellCaller

AGENT_DIRECTORY = OperationBinding(
    key="list_agents",
    family="peer",
    description=(
        "List agents by UUID, alias, and label, most recently active first, with optional "
        "filtering and cursor pagination. "
        "Returns {agents, next_cursor, total}."
    ),
    sdk=sdk_binding(
        ReadAgentDirectory,
        result=AgentDirectoryRead,
        call=directory_sdk,
        unavailable="cluster_unavailable",
    ),
    mcp=mcp_binding(AgentDirectoryQuery, AgentDirectoryPage[int], directory_mcp),
)

GET_STATUS = OperationBinding(
    key="get_status",
    family="peer",
    description=(
        "Read status of an agent by numeric alias or UUID string; status is "
        "running, idling, or unavailable when it cannot be observed. "
        "For a Cloud Personal Agent, last_seen_at is when it last called Meiva as itself."
    ),
    sdk=sdk_binding(
        ReadAgentStatus,
        result=AgentStatusRead,
        call=get_status_sdk,
    ),
    mcp=mcp_binding(GetStatusQuery, AgentStatusRow, get_status_mcp),
)

GET_LAST_MESSAGE = OperationBinding(
    key="get_last_message",
    family="peer",
    description="Read the latest reply/message from an agent by numeric alias or UUID string.",
    sdk=sdk_binding(
        ReadAgentLastMessage,
        result=AgentLastMessageRead,
        call=get_last_message_sdk,
    ),
    mcp=mcp_binding(GetLastMessageQuery, AgentMessageRow, get_last_message_mcp),
)

HOST_INVENTORY = OperationBinding(
    key="list_machines",
    family="peer",
    description=(
        "List registered hosts available in the cluster for choosing spawn_agent placement and "
        "inspecting cluster health."
    ),
    mcp=mcp_binding(HostInventoryQuery, HostListResult, list_hosts_mcp),
)

SEND_MESSAGE = OperationBinding(
    key="send_message",
    family="peer",
    description=(
        "Send an agent-to-agent message to any agent by numeric alias or UUID string. "
        "The answer is `delivered`: the target's inbox holds the message (whether it has been "
        "read is separate). The send is one direct call: if the target does not exist or its "
        "machine cannot be reached, it fails with the reason and nothing is sent later. When the "
        "failure says the message may have been delivered, sending again with the same "
        "operation_key is safe. "
        "Every send is appended to the target's pending queue in arrival order. Optional delivery "
        "is steer (default) to also ask a running turn to flush all pending messages together at "
        "its next tool-call boundary, or queue to only enqueue for the next steer or turn end. An "
        "idle target starts one turn with its pending queue either way. "
        "Strictly for inter-agent communication; do NOT use this to talk to the human user "
        "(use display_to_user or ask instead)."
    ),
    sdk=sdk_binding(
        SendToAgent,
        result=SendDelivered,
        call=send_message_sdk,
    ),
    mcp=mcp_binding(SendMessageQuery, SendDelivered, send_message_mcp, caller="required"),
)

SPAWN_AGENT = OperationBinding(
    key="spawn_agent",
    family="peer",
    description=(
        "Spawn a new worker agent across any configured harness "
        "(meiva, claude_code, codex, antigravity), or fork an agent when "
        "fork_from is set (same host and harness; model/label optional on fork)."
    ),
    sdk=sdk_binding(
        SpawnAgent,
        result=SpawnAccepted,
        call=spawn_agent_sdk,
    ),
    mcp=mcp_binding(SpawnAgentQuery, SpawnAgentResult, spawn_agent_mcp, caller="required"),
)

INTERRUPT_AGENT = OperationBinding(
    key="interrupt_agent",
    family="peer",
    description=(
        "Interrupt the current running turn of an agent by numeric alias or UUID string, "
        "optionally delivering a message. If the turn cannot be interrupted, the message is queued."
    ),
    sdk=sdk_binding(
        InterruptAgent,
        result=AgentInterruptResult,
        call=interrupt_agent_sdk,
    ),
    mcp=mcp_binding(InterruptAgentQuery, InterruptAgentResult, interrupt_agent_mcp),
)

CREATE_SCHEDULE = OperationBinding(
    key="create_schedule",
    family="schedules",
    description=(
        "Create a schedule on this host with trigger_kind ('at', 'cron', or 'every') "
        "that delivers a message to any agent of the cluster. target_agent accepts numeric "
        "alias or UUID string. timezone is an IANA name and defaults to this host's system "
        "timezone."
    ),
    sdk=sdk_binding(
        CreateSchedule,
        result=ScheduleWritten,
        call=create_schedule_sdk,
    ),
    mcp=mcp_binding(
        CreateScheduleQuery, CapabilityScheduleRow, create_schedule_mcp, caller="optional"
    ),
)

MANAGE_SCHEDULE = OperationBinding(
    key="manage_schedule",
    family="schedules",
    description="Manage a schedule lifecycle: enable, disable, cancel, or run_now.",
    sdk=sdk_binding(
        ManageSchedule,
        result=ScheduleWritten,
        call=manage_schedule_sdk,
    ),
    mcp=mcp_binding(ManageScheduleQuery, CapabilityScheduleActionRow, manage_schedule_mcp),
)

LIST_SCHEDULES = OperationBinding(
    key="list_schedules",
    family="schedules",
    description=(
        "List schedules, including stopped (disabled) rows; a cancelled schedule is removed."
    ),
    sdk=sdk_binding(
        ReadScheduleDirectory,
        result=ScheduleDirectoryRead,
        call=list_schedules_sdk,
    ),
    mcp=mcp_binding(ListSchedulesQuery, ScheduleListResult, list_schedules_mcp),
)

GET_SCHEDULE = OperationBinding(
    key="get_schedule",
    family="schedules",
    description="Get details of a single schedule by ID.",
    sdk=sdk_binding(
        ReadScheduleDetails,
        result=ScheduleDirectoryRead,
        call=get_schedule_sdk,
    ),
    mcp=mcp_binding(GetScheduleQuery, CapabilityScheduleRow, get_schedule_mcp),
)

MEMORY_SEARCH = OperationBinding(
    key="memory_search",
    family="memory",
    description="Semantic search over the shared cluster memory vault.",
    sdk=sdk_binding(
        SearchMemory,
        result=MemorySearchRead,
        call=search_memory_sdk,
    ),
    mcp=mcp_binding(MemorySearchQuery, MemorySearchResult, search_memory_mcp),
)

MEMORY_READ = OperationBinding(
    key="memory_read",
    family="memory",
    description="Read a note or file inside the shared cluster memory vault by relative path.",
    mcp=mcp_binding(MemoryReadQuery, MemoryReadResult, read_memory_mcp),
)

IDENTITY = OperationBinding(
    key="identity",
    family="self",
    description="Read the calling agent's verified UUID, workspace and alias.",
    sdk=sdk_binding(
        IdentifyCaller,
        result=CallerIdentity,
        local_call=identity_sdk,
        service_required=False,
    ),
)

CLAIM_ALIAS = OperationBinding(
    key="claim_alias",
    family="self",
    description=(
        "Get the calling agent's alias, the small number people use to name it. An agent shown to "
        "the user has one already; a hidden agent gets one with this call. Fails while a host "
        "of the fleet does not answer."
    ),
    sdk=sdk_binding(
        ClaimAlias,
        result=AliasClaimed,
        call=claim_alias_sdk,
    ),
    mcp=mcp_binding(ClaimAliasQuery, ClaimAliasResult, claim_alias_mcp, caller="required"),
)

SET_LABEL = OperationBinding(
    key="set_label",
    family="self",
    description=(
        "Update the calling external agent's own role label in the cluster directory. "
        "Pass an empty string to clear the label."
    ),
    mcp=mcp_binding(SetLabelQuery, SetLabelResult, set_label_mcp, caller="required"),
)

GET_INBOX = OperationBinding(
    key="get_inbox",
    family="self",
    description=(
        "Read the caller's inbox. Message content is human chat or an MMHR system note "
        "whose first line identifies the input and sender."
    ),
    mcp=mcp_binding(GetInboxQuery, InboxPageResult, get_inbox_mcp, caller="required"),
)

ACK_INBOX = OperationBinding(
    key="ack_inbox",
    family="self",
    description="Acknowledge processed external inbox message IDs for the calling agent.",
    mcp=mcp_binding(AckInboxQuery, InboxAckResult, ack_inbox_mcp, caller="required"),
)

DISPLAY_TO_USER = OperationBinding(
    key="display_to_user",
    family="self",
    description=(
        "Durable presentation from the calling external agent to the human user inside the Meiva UI "
        "(tracked in DB with unread state). Strictly independent of send_message (which is "
        "agent-to-agent). Use this to deliver updates or final answers to the human user, "
        "optionally with composer suggestions, an inbox_id being answered, or an idempotency "
        "operation_key."
    ),
    mcp=mcp_binding(
        DisplayToUserQuery, DisplayToUserResult, display_to_user_mcp, caller="required"
    ),
)

ASK = OperationBinding(
    key="ask",
    family="self",
    description=(
        "Ask the human user one or more persistent structured questions inside the Meiva UI "
        "(text, single_select, or multi_select) without ending your turn. Questions remain open "
        "until answered by the user or withdrawn with close_question."
    ),
    sdk=sdk_binding(
        AskUser,
        result=QuestionsAsked,
        call=ask_user_sdk,
    ),
    mcp=mcp_binding(AskQuery, AskQuestionsResult, ask_mcp, caller="required"),
)

CLOSE_QUESTION = OperationBinding(
    key="close_question",
    family="self",
    description="Withdraw an open unanswered question previously asked via ask.",
    sdk=sdk_binding(
        CloseUserQuestion,
        result=QuestionClosed,
        call=close_user_question_sdk,
    ),
    mcp=mcp_binding(CloseQuestionQuery, CloseQuestionResult, close_question_mcp, caller="required"),
)

LIST_OPEN_QUESTIONS = OperationBinding(
    key="list_open_questions",
    family="self",
    description="Inspect currently unanswered open questions for the calling external agent.",
    mcp=mcp_binding(
        ListOpenQuestionsQuery, OpenQuestionsResult, list_open_questions_mcp, caller="required"
    ),
)

SET_STEPS = OperationBinding(
    key="set_steps",
    family="self",
    description=(
        "Replace (or clear with []) the calling agent's pinned user-facing steps checklist "
        "shown above the Meiva UI composer. Pass a concise goal sentence stating what the "
        "steps accomplish whenever steps is non-empty; clearing with [] takes no goal. Each "
        "item has title and status ('pending', 'in_progress', 'paused', 'done', 'skipped'). "
        "Mark a step 'paused', not 'in_progress', while it waits for a person or an external "
        "result, and say what it waits for in the title. Update at stage transitions, replans, "
        "completion, or waits."
    ),
    sdk=sdk_binding(
        SetSteps,
        result=StepsUpdatedResult,
        call=set_steps_sdk,
    ),
    mcp=mcp_binding(SetStepsQuery, StepsResult, set_steps_mcp, caller="required"),
)

SCHEDULE_SEND = OperationBinding(
    key="schedule_send",
    family="schedule-process",
    description=(
        "Send a message from a running schedule process to an Agent named by UUID or alias; a "
        "repeated operation key delivers once."
    ),
    sdk=schedule_sdk_binding(
        SendFromSchedule,
        result=SendDelivered,
        call=send_from_schedule_sdk,
    ),
)

SHELL_ALLOCATE = OperationBinding(
    key="shell_allocate",
    family="shell",
    description="Allocate a persistent shell session owned by the calling agent.",
    sdk=sdk_binding(
        AllocateShellSession,
        result=ShellSessionAllocated,
        call=allocate_shell_sdk,
    ),
)

SHELL_RENEW = OperationBinding(
    key="shell_renew",
    family="shell",
    description="Extend the expiry of the calling agent's active shell session.",
    sdk=sdk_binding(
        RenewShellSession,
        result=ShellSessionRenewed,
        call=renew_shell_sdk,
    ),
)

SHELL_RELEASE = OperationBinding(
    key="shell_release",
    family="shell",
    description="Release one of the calling agent's shell sessions.",
    sdk=sdk_binding(
        ReleaseShellSession,
        result=ShellSessionReleased,
        call=release_shell_sdk,
    ),
)

SHELL_LIST = OperationBinding(
    key="shell_list",
    family="shell",
    description="List the calling agent's active shell sessions and their PTY socket.",
    sdk=sdk_binding(
        ListShellSessions,
        result=ShellSessionsListed,
        call=list_shells_sdk,
    ),
)

SHELL_COMPLETE_BACKGROUND = OperationBinding(
    key="shell_complete_background",
    family="shell",
    description=(
        "Complete a background shell session and deliver its completion notice; a detached "
        "caller proves its own agent and completion token."
    ),
    sdk=ShellCompletionSdkBinding(
        CompleteBackgroundShell, complete_background_shell_sdk, result=BackgroundShellCompleted
    ),
)

RECORD_MODEL_CALL = OperationBinding(
    key="record_model_call",
    family="self",
    description=(
        "Book one model call an SDK operation made for the calling agent, such as understand or "
        "web.fetch. A repeated call id is booked once."
    ),
    sdk=sdk_binding(
        RecordModelCall,
        result=ModelCallRecorded,
        call=record_model_call_sdk,
    ),
)

SELF_RESTART = OperationBinding(
    key="self_restart",
    family="lifecycle",
    description="Queue a harness switch for the calling agent at the end of its turn.",
    sdk=sdk_binding(
        RestartSelf,
        result=RestartQueued,
        call=restart_self_sdk,
    ),
)

SELF_TIMELINE = OperationBinding(
    key="self_timeline",
    family="lifecycle",
    description="Read the calling agent's live timeline page, newest first.",
    sdk=sdk_binding(
        ReadSelfTimeline,
        result=SelfTimelineRead,
        call=self_timeline_sdk,
    ),
)


OPERATIONS = OperationTable(
    (
        AGENT_DIRECTORY,
        GET_STATUS,
        GET_LAST_MESSAGE,
        HOST_INVENTORY,
        SEND_MESSAGE,
        SPAWN_AGENT,
        INTERRUPT_AGENT,
        CREATE_SCHEDULE,
        MANAGE_SCHEDULE,
        LIST_SCHEDULES,
        GET_SCHEDULE,
        SCHEDULE_SEND,
        MEMORY_SEARCH,
        MEMORY_READ,
        IDENTITY,
        CLAIM_ALIAS,
        SET_LABEL,
        GET_INBOX,
        ACK_INBOX,
        DISPLAY_TO_USER,
        ASK,
        CLOSE_QUESTION,
        LIST_OPEN_QUESTIONS,
        SET_STEPS,
        SHELL_ALLOCATE,
        SHELL_RENEW,
        SHELL_RELEASE,
        SHELL_LIST,
        SHELL_COMPLETE_BACKGROUND,
        RECORD_MODEL_CALL,
        SELF_RESTART,
        SELF_TIMELINE,
        *USER_BINDINGS,
    )
)

# meiva:note
# Provider-visible peer tool names mapped to the rows that own them.
PROVIDER_TOOL_NAMES: tuple[tuple[str, str], ...] = (
    ("list_agents", "list_agents"),
    ("get_status", "get_status"),
    ("get_last_message", "get_last_message"),
    ("interrupt_agent", "interrupt"),
)


def provider_tools(*, service_available: bool) -> tuple[str, ...]:
    if not service_available:
        return ()
    keys = {operation.key for operation in OPERATIONS}
    return tuple(name for key, name in PROVIDER_TOOL_NAMES if key in keys)


_LOCAL_CREATE_SCHEDULE_DESCRIPTION = (
    "Create a schedule on this host with trigger_kind ('at', 'cron', or 'every'). Pass exactly "
    "one of `message` (with `target_agent`) or Python `script` (which may define `def run()` "
    "returning `ScheduleRunResult`, optionally naming `target_agent` as default wake target; "
    "if omitted, `wake()` targets `caller`). timezone is an IANA name and defaults to this "
    "host's system timezone."
)


def _local_create_schedule_tool(service: HostCapabilityService) -> McpTool:
    async def call(query: BaseModel, context: McpToolContext) -> BaseModel:
        if not isinstance(query, CreateLocalScheduleQuery):
            raise TypeError(f"Expected CreateLocalScheduleQuery, got {type(query).__name__}")
        external = await admit_mcp_caller("optional", query, context)
        return await create_schedule_local_mcp(service, query, external)

    return McpTool.bind(
        CREATE_SCHEDULE.key,
        _LOCAL_CREATE_SCHEDULE_DESCRIPTION,
        CreateLocalScheduleQuery,
        CapabilityScheduleRow,
        call,
    )


def local_mcp_tools(service: HostCapabilityService, claim: McpTool) -> tuple[McpTool, ...]:
    local_create = _local_create_schedule_tool(service)
    base_tools = tuple(
        local_create if tool.name == CREATE_SCHEDULE.key else tool for tool in mcp_tools(service)
    )
    return (claim, *base_tools)


def mcp_tools(service: HostCapabilityService) -> tuple[McpTool, ...]:
    tools: list[McpTool] = []
    for operation, binding in OPERATIONS.mcp_bindings().values():

        async def call(
            query: BaseModel,
            context: McpToolContext,
            *,
            _binding: McpBinding = binding,
            _service: HostCapabilityService = service,
        ) -> BaseModel:
            external = await admit_mcp_caller(_binding.caller, query, context)
            return await _binding.call(_service, query, external)

        tools.append(
            McpTool.bind(
                operation.key,
                operation.description,
                binding.query,
                binding.result,
                call,
            )
        )
    return tuple(tools)
