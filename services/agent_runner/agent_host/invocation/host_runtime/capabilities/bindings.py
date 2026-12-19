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
    BornChainRead,
    CreateSchedule,
    ManageSchedule,
    MemorySearchRead,
    ReadBornChain,
    ReservedScheduleCall,
    ReserveScheduleCall,
    ScheduleWritten,
    SearchMemory,
    SendFromSchedule,
)
from base.agents.incarnation.host_sdk import (
    AgentDirectoryRead,
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    InterruptAgent,
    ReadAgentDirectory,
    ReadAgentLastMessage,
    ReadAgentStatus,
    ReadScheduleDetails,
    ReadScheduleDirectory,
    ScheduleDirectoryRead,
    SendAccepted,
    SendToAgent,
    SpawnAccepted,
    SpawnAgent,
)
from base.api_contracts.agent_roster import (
    AgentDirectoryPage,
    AgentDirectoryQuery,
    AgentDirectoryRow,
)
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
    HostRow,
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
from base.native_process.ownership import OwnedProcess
from services.agent_runner.agent_host.invocation.host_schedules import ScheduleNotFoundError
from services.agent_runner.external_mcp.protocol import McpTool, McpToolContext

from .decisions import ScheduleSpec, schedule_spec, sdk_schedule_row
from .mcp_caller import McpCallerRule, admit_mcp_caller, validate_mcp_caller_query
from .peer import HostSnapshot
from .reads import memory_hits
from .schedule_process import ScheduleProcess
from .service import AgentCaller, ExternalCaller, HostCapabilityService, UnknownAgentError


@dataclass(frozen=True, slots=True)
class ScheduleProcessCaller:
    process: ScheduleProcess
    peer: OwnedProcess
    require_active: Callable[[], None]


type SdkCaller = AgentCaller | ScheduleProcessCaller
type _SdkOutcome = HostSDKResult | HostSDKRefusal


@dataclass(frozen=True, slots=True)
class AgentSdkBinding:
    request: type[BaseModel]
    grant: Callable[[HostSDKRequest], str | None]
    call: Callable[[HostCapabilityService, AgentCaller, HostSDKRequest], Awaitable[_SdkOutcome]]
    recheck_active: bool = False
    grant_before_service: bool = False
    unavailable: Literal["unavailable", "cluster_unavailable"] = "unavailable"
    principal: Literal["agent"] = "agent"


@dataclass(frozen=True, slots=True)
class ScheduleSdkBinding:
    request: type[BaseModel]
    grant: Callable[[HostSDKRequest], str | None]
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
    grant: str | Callable[[Request], str | None] | None,
    call: Callable[[HostCapabilityService, AgentCaller, Request], Awaitable[_SdkOutcome]],
    recheck_active: bool = False,
    grant_before_service: bool = False,
    unavailable: Literal["unavailable", "cluster_unavailable"] = "unavailable",
) -> AgentSdkBinding:
    def grant_for(raw: HostSDKRequest) -> str | None:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")
        return grant(raw) if callable(grant) else grant

    async def dispatch(
        service: HostCapabilityService, caller: AgentCaller, raw: HostSDKRequest
    ) -> _SdkOutcome:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")
        return await call(service, caller, raw)

    return AgentSdkBinding(
        request=request,
        grant=grant_for,
        call=dispatch,
        recheck_active=recheck_active,
        grant_before_service=grant_before_service,
        unavailable=unavailable,
    )


def _schedule_sdk_binding[Request: BaseModel](
    request: type[Request],
    *,
    call: Callable[[HostCapabilityService, ScheduleProcessCaller, Request], Awaitable[_SdkOutcome]],
    recheck_active: bool = False,
) -> ScheduleSdkBinding:
    def grant_for(raw: HostSDKRequest) -> str | None:
        if not isinstance(raw, request):
            raise TypeError(f"SDK request {type(raw).__name__} is not {request.__name__}")
        return None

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


async def _directory_sdk(
    service: HostCapabilityService, _caller: AgentCaller, request: ReadAgentDirectory
) -> _SdkOutcome:
    query = AgentDirectoryQuery.model_validate(request, from_attributes=True)
    page = await service.list_agents(query)
    return AgentDirectoryRead(agents=page.agents, next_cursor=page.next_cursor, total=page.total)


async def _directory_mcp(
    service: HostCapabilityService, query: AgentDirectoryQuery, _caller: ExternalCaller
) -> AgentDirectoryPage[int]:
    return await service.list_agents(query)


async def _get_status_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ReadAgentStatus
) -> _SdkOutcome:
    try:
        row = await service.read_peer_status(request.target, caller)
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    return AgentStatusRead(
        status=row.status,
        agent=AgentDirectoryRow(uuid=row.uuid, alias=row.alias, label=row.label),
    )


async def _get_status_mcp(
    service: HostCapabilityService, query: GetStatusQuery, caller: ExternalCaller
) -> AgentStatusRow:
    return await service.read_peer_status(query.agent, caller)


async def _get_last_message_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ReadAgentLastMessage
) -> _SdkOutcome:
    try:
        row = await service.read_peer_message(request.target, caller)
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    return AgentLastMessageRead(
        text=row.text,
        agent=AgentDirectoryRow(uuid=row.uuid, alias=row.alias, label=row.label),
    )


async def _get_last_message_mcp(
    service: HostCapabilityService, query: GetLastMessageQuery, caller: ExternalCaller
) -> AgentMessageRow:
    return await service.read_peer_message(query.agent, caller)


async def _list_hosts_mcp(
    service: HostCapabilityService, _query: HostInventoryQuery, _caller: ExternalCaller
) -> HostListResult:
    rows = await service.list_machines()
    return HostListResult(machines=tuple(_host_row(row) for row in rows))


def _host_row(row: HostSnapshot) -> HostRow:
    return HostRow.model_validate({**row, "harnesses": tuple(row["harnesses"])})


async def _send_message_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: SendToAgent
) -> _SdkOutcome:
    try:
        await service.send_message(
            request.target, request.content, caller, operation_key=request.operation_key
        )
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    return SendAccepted()


async def _send_message_mcp(
    service: HostCapabilityService, query: SendMessageQuery, caller: ExternalCaller
) -> SendMessageResult:
    return await service.send_message(
        query.to, query.content, caller, operation_key=query.operation_key
    )


async def _spawn_agent_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: SpawnAgent
) -> _SdkOutcome:
    alias = await service.spawn_agent(request, caller)
    return SpawnAccepted(alias=alias)


async def _spawn_agent_mcp(
    service: HostCapabilityService, query: SpawnAgentQuery, caller: ExternalCaller
) -> SpawnAgentResult:
    return await service.spawn_agent(query, caller)


async def _interrupt_agent_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: InterruptAgent
) -> _SdkOutcome:
    try:
        interrupted = await service.interrupt_agent(
            request.target,
            caller,
            message=request.message,
            operation_key=request.operation_key,
        )
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    return AgentInterruptResult(interrupted=interrupted)


async def _interrupt_agent_mcp(
    service: HostCapabilityService, query: InterruptAgentQuery, caller: ExternalCaller
) -> InterruptAgentResult:
    return await service.interrupt_agent(
        query.agent,
        caller,
        message=query.message,
        operation_key=query.operation_key,
    )


async def _create_schedule_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: CreateSchedule
) -> _SdkOutcome:
    try:
        row = await service.create_schedule(schedule_spec(request), creator=caller.agent)
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    return ScheduleWritten(row=sdk_schedule_row(row))


async def _create_schedule_mcp(
    service: HostCapabilityService, query: CreateScheduleQuery, caller: ExternalCaller
) -> CapabilityScheduleRow:
    spec = ScheduleSpec(
        name=query.name,
        trigger_kind=query.trigger_kind,
        message=query.message,
        target=query.target_agent,
        run_at=query.run_at,
        cron_expr=query.cron_expr,
        interval_seconds=query.interval_seconds,
        timezone=query.timezone,
        timeout_seconds=query.timeout_seconds,
        description=query.description,
        enabled=query.enabled,
    )
    row = await service.create_schedule(spec, creator=None, external=caller.caller)
    return CapabilityScheduleRow.model_validate(row)


async def _manage_schedule_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ManageSchedule
) -> _SdkOutcome:
    try:
        row = await service.manage_schedule(
            request.schedule_id, request.operation, caller=caller.agent
        )
    except ScheduleNotFoundError:
        return HostSDKRefusal(reason="schedule_not_found")
    return ScheduleWritten(row=sdk_schedule_row(row))


async def _manage_schedule_mcp(
    service: HostCapabilityService, query: ManageScheduleQuery, _caller: ExternalCaller
) -> CapabilityScheduleActionRow:
    row = await service.manage_schedule(query.schedule_id, query.action, caller=None)
    return CapabilityScheduleActionRow.model_validate(row)


async def _list_schedules_sdk(
    service: HostCapabilityService, caller: AgentCaller, _request: ReadScheduleDirectory
) -> _SdkOutcome:
    rows = await service.list_schedules(caller.agent)
    return ScheduleDirectoryRead(rows=tuple(sdk_schedule_row(row) for row in rows))


async def _list_schedules_mcp(
    service: HostCapabilityService, _query: ListSchedulesQuery, _caller: ExternalCaller
) -> ScheduleListResult:
    rows = await service.list_schedules(None)
    return ScheduleListResult(
        schedules=tuple(CapabilityScheduleRow.model_validate(row) for row in rows)
    )


async def _get_schedule_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ReadScheduleDetails
) -> _SdkOutcome:
    try:
        row = await service.get_schedule(request.schedule_id, caller.agent)
    except ScheduleNotFoundError:
        return HostSDKRefusal(reason="schedule_not_found")
    return ScheduleDirectoryRead(rows=(sdk_schedule_row(row),))


async def _get_schedule_mcp(
    service: HostCapabilityService, query: GetScheduleQuery, _caller: ExternalCaller
) -> CapabilityScheduleRow:
    row = await service.get_schedule(query.schedule_id, None)
    return CapabilityScheduleRow.model_validate(row)


async def _search_memory_sdk(
    service: HostCapabilityService, _caller: AgentCaller, request: SearchMemory
) -> _SdkOutcome:
    rows = await service.memory_search(
        request.query,
        k=request.k,
        purpose=request.purpose,
        exclude=frozenset(request.exclude),
        deadline_s=request.deadline_seconds,
    )
    return MemorySearchRead(hits=memory_hits(rows, k=request.k))


async def _search_memory_mcp(
    service: HostCapabilityService, query: MemorySearchQuery, _caller: ExternalCaller
) -> MemorySearchResult:
    rows = await service.memory_search(query.query, k=query.k)
    return MemorySearchResult(query=query.query, results=tuple(rows))


async def _read_memory_mcp(
    service: HostCapabilityService, query: MemoryReadQuery, _caller: ExternalCaller
) -> MemoryReadResult:
    row = await service.memory_read(query.path)
    return MemoryReadResult.model_validate(row)


async def _born_chain_sdk(
    service: HostCapabilityService, caller: AgentCaller, _request: ReadBornChain
) -> _SdkOutcome:
    return BornChainRead(ancestors=service.born_chain(caller.agent))


async def _reserve_schedule_sdk(
    service: HostCapabilityService, caller: ScheduleProcessCaller, request: ReserveScheduleCall
) -> _SdkOutcome:
    try:
        ordinal = await service.reserve_schedule_call(caller.process, caller.peer, request.target)
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    return ReservedScheduleCall(ordinal=ordinal)


async def _send_from_schedule_sdk(
    service: HostCapabilityService, caller: ScheduleProcessCaller, request: SendFromSchedule
) -> _SdkOutcome:
    try:
        accepted = await service.send_from_schedule(
            caller.process,
            caller.peer,
            request.target,
            request.ordinal,
            request.content,
        )
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    if not accepted:
        return HostSDKRefusal(reason="unauthorized")
    return SendAccepted()


AGENT_DIRECTORY = OperationBinding(
    key="list_agents",
    description=(
        "List agents by UUID, alias, and label with optional filtering and cursor pagination. "
        "Returns {agents, next_cursor, total}."
    ),
    sdk=_sdk_binding(
        ReadAgentDirectory,
        grant="agents.list_agents",
        call=_directory_sdk,
        recheck_active=True,
        grant_before_service=True,
        unavailable="cluster_unavailable",
    ),
    mcp=_mcp_binding(AgentDirectoryQuery, AgentDirectoryPage[int], _directory_mcp),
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
        call=_get_status_sdk,
        recheck_active=True,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(GetStatusQuery, AgentStatusRow, _get_status_mcp),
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
        call=_get_last_message_sdk,
        recheck_active=True,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(GetLastMessageQuery, AgentMessageRow, _get_last_message_mcp),
)

HOST_INVENTORY = OperationBinding(
    key="list_machines",
    description=(
        "List registered hosts available in the cluster for choosing spawn_agent placement and "
        "inspecting cluster health."
    ),
    mcp=_mcp_binding(HostInventoryQuery, HostListResult, _list_hosts_mcp),
)

SEND_MESSAGE = OperationBinding(
    key="send_message",
    description=(
        "Send an agent-to-agent message to any agent by numeric alias or UUID string. "
        "If a numeric alias matches multiple agents, fails with candidate UUIDs so you can address by UUID. "
        "Strictly for inter-agent communication; do NOT use this to talk to the human user "
        "(use display_to_user or ask instead)."
    ),
    sdk=_sdk_binding(
        SendToAgent,
        grant="agents.send_message",
        call=_send_message_sdk,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(SendMessageQuery, SendMessageResult, _send_message_mcp, caller="required"),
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
        call=_spawn_agent_sdk,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(SpawnAgentQuery, SpawnAgentResult, _spawn_agent_mcp, caller="required"),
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
        call=_interrupt_agent_sdk,
        grant_before_service=True,
    ),
    mcp=_mcp_binding(InterruptAgentQuery, InterruptAgentResult, _interrupt_agent_mcp),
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
        call=_create_schedule_sdk,
    ),
    mcp=_mcp_binding(
        CreateScheduleQuery, CapabilityScheduleRow, _create_schedule_mcp, caller="optional"
    ),
)

MANAGE_SCHEDULE = OperationBinding(
    key="manage_schedule",
    description="Manage a schedule lifecycle: enable, disable, cancel, or run_now.",
    sdk=_sdk_binding(
        ManageSchedule,
        grant=lambda request: f"schedules.{request.operation}",
        call=_manage_schedule_sdk,
    ),
    mcp=_mcp_binding(ManageScheduleQuery, CapabilityScheduleActionRow, _manage_schedule_mcp),
)

LIST_SCHEDULES = OperationBinding(
    key="list_schedules",
    description=("List this host's schedules, including completed, cancelled, and disabled rows."),
    sdk=_sdk_binding(
        ReadScheduleDirectory,
        grant="schedules.list",
        call=_list_schedules_sdk,
    ),
    mcp=_mcp_binding(ListSchedulesQuery, ScheduleListResult, _list_schedules_mcp),
)

GET_SCHEDULE = OperationBinding(
    key="get_schedule",
    description="Get details of a single schedule by ID.",
    sdk=_sdk_binding(
        ReadScheduleDetails,
        grant="schedules.get",
        call=_get_schedule_sdk,
    ),
    mcp=_mcp_binding(GetScheduleQuery, CapabilityScheduleRow, _get_schedule_mcp),
)

MEMORY_SEARCH = OperationBinding(
    key="memory_search",
    description="Semantic search over the shared cluster memory vault.",
    sdk=_sdk_binding(
        SearchMemory,
        grant="memory.search",
        call=_search_memory_sdk,
    ),
    mcp=_mcp_binding(MemorySearchQuery, MemorySearchResult, _search_memory_mcp),
)

MEMORY_READ = OperationBinding(
    key="memory_read",
    description="Read a note or file inside the shared cluster memory vault by relative path.",
    mcp=_mcp_binding(MemoryReadQuery, MemoryReadResult, _read_memory_mcp),
)

BORN_CHAIN = OperationBinding(
    key="born_chain",
    description="Read the immutable birth chain above the calling agent, nearest first.",
    sdk=_sdk_binding(
        ReadBornChain,
        grant=None,
        call=_born_chain_sdk,
    ),
)

SCHEDULE_RESERVE = OperationBinding(
    key="schedule_reserve",
    description=(
        "Reserve the next call ordinal of a running schedule process for a numeric Agent alias."
    ),
    sdk=_schedule_sdk_binding(
        ReserveScheduleCall,
        call=_reserve_schedule_sdk,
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
        call=_send_from_schedule_sdk,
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
