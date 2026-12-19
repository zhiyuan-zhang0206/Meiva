# meiva:note
# The one operation table of `HostCapabilityService`: each row carries the operation's key,
# description, strict contract and dispatch for its SDK socket and/or MCP binding. The socket
# routes and the MCP connector mount the same rows, so a name, schema, principal rule or result
# cannot exist on one transport without the other's row.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from base.agents.incarnation.host_capability_wire import (
    CreateSchedule,
    ManageSchedule,
    ReadBornChain,
    ReserveScheduleCall,
    SearchMemory,
    SendFromSchedule,
)
from base.agents.incarnation.host_sdk import (
    AskUser,
    CloseUserQuestion,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    IdentifyCaller,
    InterruptAgent,
    ReadAgentDirectory,
    ReadAgentLastMessage,
    ReadAgentStatus,
    ReadScheduleDetails,
    ReadScheduleDirectory,
    SendToAgent,
    SetSteps,
    SpawnAgent,
)
from base.api_contracts.agent_roster import AgentDirectoryPage, AgentDirectoryQuery
from base.api_contracts.memory_search import (
    MemoryReadQuery,
    MemoryReadResult,
    MemorySearchQuery,
    MemorySearchResult,
)
from base.api_contracts.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    GetLastMessageQuery,
    GetStatusQuery,
    HostListResult,
    InterruptAgentQuery,
    InterruptAgentResult,
    SendMessageQuery,
    SendMessageResult,
    SpawnAgentQuery,
    SpawnAgentResult,
)
from base.api_contracts.peer_capability import (
    ListMachinesQuery as HostInventoryQuery,
)
from base.api_contracts.schedule_capability import (
    CapabilityScheduleActionRow,
    CapabilityScheduleRow,
    CreateScheduleQuery,
    GetScheduleQuery,
    ListSchedulesQuery,
    ManageScheduleQuery,
    ScheduleListResult,
)
from base.api_contracts.self_capability import (
    AckInboxQuery,
    AskQuery,
    AskQuestionsResult,
    CloseQuestionQuery,
    CloseQuestionResult,
    DisplayToUserQuery,
    DisplayToUserResult,
    GetInboxQuery,
    InboxAckResult,
    InboxPageResult,
    ListOpenQuestionsQuery,
    OpenQuestionsResult,
    RegisterAgentQuery,
    RegisterAgentResult,
    SetLabelQuery,
    SetLabelResult,
    SetStepsQuery,
    StepsResult,
)
from services.agent_runner.external_mcp.protocol import McpTool, McpToolContext

from .callers import AgentCaller, ExternalCaller, ScheduleProcessCaller
from .handlers import (
    ack_inbox_mcp,
    ask_mcp,
    ask_user_sdk,
    born_chain_sdk,
    close_question_mcp,
    close_user_question_sdk,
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
    manage_schedule_mcp,
    manage_schedule_sdk,
    read_memory_mcp,
    register_agent_mcp,
    reserve_schedule_sdk,
    search_memory_mcp,
    search_memory_sdk,
    send_from_schedule_sdk,
    send_message_mcp,
    send_message_sdk,
    set_label_mcp,
    set_steps_mcp,
    set_steps_sdk,
    spawn_agent_mcp,
    spawn_agent_sdk,
)
from .mcp_caller import McpCallerRule, admit_mcp_caller, validate_mcp_caller_query
from .service import HostCapabilityService

type SdkCaller = AgentCaller | ScheduleProcessCaller
type _SdkOutcome = HostSDKResult | HostSDKRefusal
type _Grant = str | tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AgentSdkBinding:
    request: type[BaseModel]
    grant: Callable[[HostSDKRequest], _Grant | None]
    call: Callable[
        [HostCapabilityService | None, AgentCaller, HostSDKRequest], Awaitable[_SdkOutcome]
    ]
    recheck_active: bool = False
    grant_before_service: bool = False
    service_required: bool = True
    unavailable: Literal["unavailable", "cluster_unavailable"] = "unavailable"
    principal: Literal["agent"] = "agent"


@dataclass(frozen=True, slots=True)
class ScheduleSdkBinding:
    request: type[BaseModel]
    grant: Callable[[HostSDKRequest], None]
    call: Callable[
        [HostCapabilityService, ScheduleProcessCaller, HostSDKRequest], Awaitable[_SdkOutcome]
    ]
    recheck_active: bool = False
    unavailable: Literal["unavailable", "cluster_unavailable"] = "unavailable"
    principal: Literal["schedule_process"] = "schedule_process"


type SdkBinding = AgentSdkBinding | ScheduleSdkBinding


@dataclass(frozen=True, slots=True)
class McpBinding:
    query: type[BaseModel]
    result: type[BaseModel]
    call: Callable[[HostCapabilityService, BaseModel, ExternalCaller], Awaitable[BaseModel]]
    caller: McpCallerRule = "none"


@dataclass(frozen=True, slots=True)
class OperationBinding:
    key: str
    description: str
    sdk: SdkBinding | None = None
    mcp: McpBinding | None = None


@dataclass(frozen=True, slots=True)
class OperationTable:
    rows: tuple[OperationBinding, ...]

    def __post_init__(self) -> None:
        keys: set[str] = set()
        requests: set[type[BaseModel]] = set()
        for operation in self.rows:
            if operation.key in keys:
                raise ValueError(f"Duplicate capability operation: {operation.key}")
            keys.add(operation.key)
            if operation.sdk is None and operation.mcp is None:
                raise ValueError(f"Capability operation {operation.key} has no binding")
            if operation.sdk is not None:
                if operation.sdk.request in requests:
                    raise ValueError(
                        f"Duplicate SDK request binding: {operation.sdk.request.__name__}"
                    )
                requests.add(operation.sdk.request)
            if operation.mcp is not None:
                validate_mcp_caller_query(operation.key, operation.mcp.query, operation.mcp.caller)

    def __iter__(self) -> Iterator[OperationBinding]:
        return iter(self.rows)

    def mcp_bindings(self) -> dict[str, tuple[OperationBinding, McpBinding]]:
        bindings: dict[str, tuple[OperationBinding, McpBinding]] = {}
        for operation in self.rows:
            if operation.mcp is not None:
                bindings[operation.key] = (operation, operation.mcp)
        return bindings


def _sdk_binding[Request: BaseModel](
    request: type[Request],
    *,
    grant: _Grant | Callable[[Request], _Grant | None] | None,
    call: Callable[[HostCapabilityService, AgentCaller, Request], Awaitable[_SdkOutcome]]
    | None = None,
    local_call: Callable[[AgentCaller, Request], Awaitable[_SdkOutcome]] | None = None,
    recheck_active: bool = False,
    grant_before_service: bool = False,
    service_required: bool = True,
    unavailable: Literal["unavailable", "cluster_unavailable"] = "unavailable",
) -> AgentSdkBinding:
    if (call is None) == (local_call is None):
        raise TypeError("An SDK binding needs either a service call or a local call")

    def grant_for(raw: HostSDKRequest) -> _Grant | None:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")
        return grant(raw) if callable(grant) else grant

    async def dispatch(
        service: HostCapabilityService | None, caller: AgentCaller, raw: HostSDKRequest
    ) -> _SdkOutcome:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")
        if local_call is not None:
            return await local_call(caller, raw)
        if call is None or service is None:
            raise RuntimeError("Capability service is unavailable")
        return await call(service, caller, raw)

    return AgentSdkBinding(
        request=request,
        grant=grant_for,
        call=dispatch,
        recheck_active=recheck_active,
        grant_before_service=grant_before_service,
        service_required=service_required,
        unavailable=unavailable,
    )


def _schedule_sdk_binding[Request: BaseModel](
    request: type[Request],
    *,
    call: Callable[[HostCapabilityService, ScheduleProcessCaller, Request], Awaitable[_SdkOutcome]],
    recheck_active: bool = False,
) -> ScheduleSdkBinding:
    def grant_for(raw: HostSDKRequest) -> None:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")

    async def dispatch(
        service: HostCapabilityService, caller: ScheduleProcessCaller, raw: HostSDKRequest
    ) -> _SdkOutcome:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")
        return await call(service, caller, raw)

    return ScheduleSdkBinding(
        request=request,
        grant=grant_for,
        call=dispatch,
        recheck_active=recheck_active,
    )


def _mcp_binding[Query: BaseModel, Result: BaseModel](
    query: type[Query],
    result: type[Result],
    call: Callable[[HostCapabilityService, Query, ExternalCaller], Awaitable[Result]],
    *,
    caller: McpCallerRule = "none",
) -> McpBinding:
    async def dispatch(
        service: HostCapabilityService, raw: BaseModel, external: ExternalCaller
    ) -> BaseModel:
        if not isinstance(raw, query):
            raise TypeError(f"MCP query {type(raw).__name__} is not {query.__name__}")
        return await call(service, raw, external)

    return McpBinding(
        query=query,
        result=result,
        call=dispatch,
        caller=caller,
    )


AGENT_DIRECTORY = OperationBinding(
    key="list_agents",
    description=(
        "List agents by UUID, alias, and label with optional filtering and cursor pagination. "
        "Returns {agents, next_cursor, total}."
    ),
    sdk=_sdk_binding(
        ReadAgentDirectory,
        grant="agents.list_agents",
        call=directory_sdk,
        recheck_active=True,
        grant_before_service=True,
        unavailable="cluster_unavailable",
    ),
    mcp=_mcp_binding(AgentDirectoryQuery, AgentDirectoryPage[int], directory_mcp),
)

GET_STATUS = OperationBinding(
    key="get_status",
    description=(
        "Read status of an agent by numeric alias or UUID string; status is "
        "running, idling, or unavailable when it cannot be observed. "
        "If a numeric alias matches multiple agents, fails with candidate UUIDs so you can address by UUID."
    ),
    sdk=_sdk_binding(
        ReadAgentStatus,
        grant="agents.get_status",
        call=get_status_sdk,
        recheck_active=True,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(GetStatusQuery, AgentStatusRow, get_status_mcp),
)

GET_LAST_MESSAGE = OperationBinding(
    key="get_last_message",
    description=(
        "Read the latest reply/message from an agent by numeric alias or UUID string. "
        "If a numeric alias matches multiple agents, fails with candidate UUIDs so you can address by UUID."
    ),
    sdk=_sdk_binding(
        ReadAgentLastMessage,
        grant="agents.get_last_message",
        call=get_last_message_sdk,
        recheck_active=True,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(GetLastMessageQuery, AgentMessageRow, get_last_message_mcp),
)

HOST_INVENTORY = OperationBinding(
    key="list_machines",
    description=(
        "List registered hosts available in the cluster for choosing spawn_agent placement and "
        "inspecting cluster health."
    ),
    mcp=_mcp_binding(HostInventoryQuery, HostListResult, list_hosts_mcp),
)

SEND_MESSAGE = OperationBinding(
    key="send_message",
    description=(
        "Send an agent-to-agent message to any agent by numeric alias or UUID string. "
        "Every send is appended to the target's pending queue in arrival order. Optional delivery "
        "is steer (default) to also ask a running turn to flush all pending messages together at "
        "its next tool-call boundary, or queue to only enqueue for the next steer or turn end. "
        "If a numeric alias matches multiple agents, fails with candidate UUIDs so you can address by UUID. "
        "Strictly for inter-agent communication; do NOT use this to talk to the human user "
        "(use display_to_user or ask instead)."
    ),
    sdk=_sdk_binding(
        SendToAgent,
        grant="agents.send_message",
        call=send_message_sdk,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(SendMessageQuery, SendMessageResult, send_message_mcp, caller="required"),
)

SPAWN_AGENT = OperationBinding(
    key="spawn_agent",
    description=(
        "Spawn a new worker agent (or fork from an existing agent) across any configured "
        "harness (meiva, claude_code, codex, antigravity)."
    ),
    sdk=_sdk_binding(
        SpawnAgent,
        grant="agents.spawn",
        call=spawn_agent_sdk,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(SpawnAgentQuery, SpawnAgentResult, spawn_agent_mcp, caller="required"),
)

INTERRUPT_AGENT = OperationBinding(
    key="interrupt_agent",
    description=(
        "Interrupt the current running turn of an agent by numeric alias or UUID string, "
        "optionally delivering a message. If the turn cannot be interrupted, the message is queued. "
        "Fails with candidate UUIDs if a numeric alias matches multiple agents."
    ),
    sdk=_sdk_binding(
        InterruptAgent,
        grant="agents.interrupt",
        call=interrupt_agent_sdk,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(InterruptAgentQuery, InterruptAgentResult, interrupt_agent_mcp),
)

CREATE_SCHEDULE = OperationBinding(
    key="create_schedule",
    description=(
        "Create a schedule on this host with trigger_kind ('at', 'cron', or 'every') "
        "that delivers a message to any agent of the cluster. target_agent accepts numeric "
        "alias or UUID string (failing with candidate UUIDs if a numeric alias is ambiguous). "
        "timezone is an IANA name and defaults to this host's system timezone."
    ),
    sdk=_sdk_binding(
        CreateSchedule,
        grant=lambda request: f"schedules.{request.trigger_kind}",
        call=create_schedule_sdk,
    ),
    mcp=_mcp_binding(
        CreateScheduleQuery, CapabilityScheduleRow, create_schedule_mcp, caller="optional"
    ),
)

MANAGE_SCHEDULE = OperationBinding(
    key="manage_schedule",
    description="Manage a schedule lifecycle: enable, disable, cancel, or run_now.",
    sdk=_sdk_binding(
        ManageSchedule,
        grant=lambda request: f"schedules.{request.operation}",
        call=manage_schedule_sdk,
    ),
    mcp=_mcp_binding(ManageScheduleQuery, CapabilityScheduleActionRow, manage_schedule_mcp),
)

LIST_SCHEDULES = OperationBinding(
    key="list_schedules",
    description=("List this host's schedules, including completed, cancelled, and disabled rows."),
    sdk=_sdk_binding(
        ReadScheduleDirectory,
        grant="schedules.list",
        call=list_schedules_sdk,
    ),
    mcp=_mcp_binding(ListSchedulesQuery, ScheduleListResult, list_schedules_mcp),
)

GET_SCHEDULE = OperationBinding(
    key="get_schedule",
    description="Get details of a single schedule by ID.",
    sdk=_sdk_binding(
        ReadScheduleDetails,
        grant="schedules.get",
        call=get_schedule_sdk,
    ),
    mcp=_mcp_binding(GetScheduleQuery, CapabilityScheduleRow, get_schedule_mcp),
)

MEMORY_SEARCH = OperationBinding(
    key="memory_search",
    description="Semantic search over the shared cluster memory vault.",
    sdk=_sdk_binding(
        SearchMemory,
        grant="memory.search",
        call=search_memory_sdk,
    ),
    mcp=_mcp_binding(MemorySearchQuery, MemorySearchResult, search_memory_mcp),
)

MEMORY_READ = OperationBinding(
    key="memory_read",
    description="Read a note or file inside the shared cluster memory vault by relative path.",
    mcp=_mcp_binding(MemoryReadQuery, MemoryReadResult, read_memory_mcp),
)

BORN_CHAIN = OperationBinding(
    key="born_chain",
    description="Read the immutable birth chain above the calling agent, nearest first.",
    sdk=_sdk_binding(
        ReadBornChain,
        grant=None,
        call=born_chain_sdk,
    ),
)

IDENTITY = OperationBinding(
    key="identity",
    description="Read the calling agent's verified UUID, workspace and legacy alias.",
    sdk=_sdk_binding(
        IdentifyCaller,
        grant=("self.AGENT_ID", "self.AGENT_UUID"),
        local_call=identity_sdk,
        grant_before_service=True,
        service_required=False,
    ),
)

REGISTER_AGENT = OperationBinding(
    key="register_agent",
    description=(
        "Register a new Meiva agent for this conversation and return its UUID, alias, and label. "
        "Returning conversations reuse their UUID."
    ),
    mcp=_mcp_binding(RegisterAgentQuery, RegisterAgentResult, register_agent_mcp),
)

SET_LABEL = OperationBinding(
    key="set_label",
    description=(
        "Update the calling external agent's own role label in the cluster directory. "
        "Pass an empty string to clear the label."
    ),
    mcp=_mcp_binding(SetLabelQuery, SetLabelResult, set_label_mcp, caller="required"),
)

GET_INBOX = OperationBinding(
    key="get_inbox",
    description=(
        "Read the caller's inbox. Message content is human chat or an MMH system note "
        "whose first line identifies the input and sender."
    ),
    mcp=_mcp_binding(GetInboxQuery, InboxPageResult, get_inbox_mcp, caller="required"),
)

ACK_INBOX = OperationBinding(
    key="ack_inbox",
    description="Acknowledge processed external inbox message IDs for the calling agent.",
    mcp=_mcp_binding(AckInboxQuery, InboxAckResult, ack_inbox_mcp, caller="required"),
)

DISPLAY_TO_USER = OperationBinding(
    key="display_to_user",
    description=(
        "Durable presentation from the calling external agent to the human user inside the Meiva UI "
        "(tracked in DB with unread state). Strictly independent of send_message (which is "
        "agent-to-agent). Use this to deliver updates or final answers to the human user, "
        "optionally with composer suggestions, an inbox_id being answered, or an idempotency "
        "operation_key. A paired Antigravity caller can claim a proved final by supplying its "
        "native_key and the corresponding inbox_id."
    ),
    mcp=_mcp_binding(
        DisplayToUserQuery, DisplayToUserResult, display_to_user_mcp, caller="required"
    ),
)

ASK = OperationBinding(
    key="ask",
    description=(
        "Ask the human user one or more persistent structured questions inside the Meiva UI "
        "(text, single_select, or multi_select) without ending your turn. Questions remain open "
        "until answered by the user or withdrawn with close_question."
    ),
    sdk=_sdk_binding(
        AskUser,
        grant="ui.ask",
        call=ask_user_sdk,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(AskQuery, AskQuestionsResult, ask_mcp, caller="required"),
)

CLOSE_QUESTION = OperationBinding(
    key="close_question",
    description="Withdraw an open unanswered question previously asked via ask.",
    sdk=_sdk_binding(
        CloseUserQuestion,
        grant="ui.close_question",
        call=close_user_question_sdk,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(
        CloseQuestionQuery, CloseQuestionResult, close_question_mcp, caller="required"
    ),
)

LIST_OPEN_QUESTIONS = OperationBinding(
    key="list_open_questions",
    description="Inspect currently unanswered open questions for the calling external agent.",
    mcp=_mcp_binding(
        ListOpenQuestionsQuery, OpenQuestionsResult, list_open_questions_mcp, caller="required"
    ),
)

SET_STEPS = OperationBinding(
    key="set_steps",
    description=(
        "Replace (or clear with []) the calling agent's pinned user-facing steps checklist "
        "shown above the Meiva UI composer. Pass a concise goal sentence stating what the "
        "steps accomplish whenever steps is non-empty; clearing with [] takes no goal. Each "
        "item has title and status ('pending', 'in_progress', 'done', 'skipped'). Describe "
        "waits in the title. Update at stage transitions, replans, completion, or external waits."
    ),
    sdk=_sdk_binding(
        SetSteps,
        grant="ui.set_steps",
        call=set_steps_sdk,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(SetStepsQuery, StepsResult, set_steps_mcp, caller="required"),
)

SCHEDULE_RESERVE = OperationBinding(
    key="schedule_reserve",
    description=(
        "Reserve the next call ordinal of a running schedule process for a numeric Agent alias."
    ),
    sdk=_schedule_sdk_binding(
        ReserveScheduleCall,
        call=reserve_schedule_sdk,
    ),
)

SCHEDULE_SEND = OperationBinding(
    key="schedule_send",
    description=(
        "Send a message from a running schedule process to a numeric Agent alias using the call "
        "ordinal it reserved; a repeated ordinal and content delivers once."
    ),
    sdk=_schedule_sdk_binding(
        SendFromSchedule,
        call=send_from_schedule_sdk,
        recheck_active=True,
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
        SCHEDULE_RESERVE,
        SCHEDULE_SEND,
        MEMORY_SEARCH,
        MEMORY_READ,
        BORN_CHAIN,
        IDENTITY,
        REGISTER_AGENT,
        SET_LABEL,
        GET_INBOX,
        ACK_INBOX,
        DISPLAY_TO_USER,
        ASK,
        CLOSE_QUESTION,
        LIST_OPEN_QUESTIONS,
        SET_STEPS,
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
