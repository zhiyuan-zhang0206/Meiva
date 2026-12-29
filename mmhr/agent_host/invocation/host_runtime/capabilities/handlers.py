# meiva:note
# The transport adapters of the capability operation table: each handler shapes one operation
# row's SDK socket or `/mcp` request into a `HostCapabilityService` call and its answer into the
# transport's strict wire result. `bindings.py` owns the row descriptions, principal
# rules and contracts that mount these handlers.
# meiva:link mmhr/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from base.api_contracts.host.agents.agent_roster import (
    AgentDirectoryPage,
    AgentDirectoryQuery,
    AgentDirectoryRow,
)
from base.api_contracts.host.capabilities.agent.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    GetLastMessageQuery,
    GetStatusQuery,
    HostListResult,
    HostRow,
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
    HostSDKRefusal,
    HostSDKResult,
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
    ShellSessionReleased,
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
from mmhr.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasError,
)
from mmhr.agent_host.invocation.host_schedules import ScheduleNotFoundError
from mmhr.domain.inbox.host_write import MessageNotDeliveredError

from .callers import AgentCaller, DetachedShellCaller, ExternalCaller, ScheduleProcessCaller
from .peer import HostSnapshot
from .reads import memory_hits
from .schedules.decisions import ScheduleSpec, schedule_spec, sdk_schedule_row
from .service import HostCapabilityService, UnknownAgentError


async def directory_sdk(
    service: HostCapabilityService, _caller: AgentCaller, request: ReadAgentDirectory
) -> HostSDKResult | HostSDKRefusal:
    query = AgentDirectoryQuery.model_validate(request, from_attributes=True)
    page = await service.list_agents(query)
    return AgentDirectoryRead(
        agents=page.agents,
        next_cursor=page.next_cursor,
        total=page.total,
        unavailable_hosts=page.unavailable_hosts,
    )


async def directory_mcp(
    service: HostCapabilityService, query: AgentDirectoryQuery, _caller: ExternalCaller
) -> AgentDirectoryPage[int]:
    return await service.list_agents(query)


async def get_status_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ReadAgentStatus
) -> HostSDKResult | HostSDKRefusal:
    try:
        row = await service.read_peer_status(request.target, caller)
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    return AgentStatusRead(
        status=row.status,
        agent=AgentDirectoryRow(uuid=row.uuid, alias=row.alias, label=row.label),
        working=row.working,
        active=row.active,
        liveness=row.liveness,
        last_seen_at=row.last_seen_at,
        unavailable_hosts=row.unavailable_hosts,
    )


async def get_status_mcp(
    service: HostCapabilityService, query: GetStatusQuery, caller: ExternalCaller
) -> AgentStatusRow:
    return await service.read_peer_status(query.agent, caller)


async def get_last_message_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ReadAgentLastMessage
) -> HostSDKResult | HostSDKRefusal:
    try:
        row = await service.read_peer_message(request.target, caller)
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    return AgentLastMessageRead(
        text=row.text,
        agent=AgentDirectoryRow(uuid=row.uuid, alias=row.alias, label=row.label),
    )


async def get_last_message_mcp(
    service: HostCapabilityService, query: GetLastMessageQuery, caller: ExternalCaller
) -> AgentMessageRow:
    return await service.read_peer_message(query.agent, caller)


async def list_hosts_mcp(
    service: HostCapabilityService, _query: HostInventoryQuery, _caller: ExternalCaller
) -> HostListResult:
    rows = await service.list_machines()
    return HostListResult(machines=tuple(_host_row(row) for row in rows))


def _host_row(row: HostSnapshot) -> HostRow:
    return HostRow.model_validate({**row, "harnesses": tuple(row["harnesses"])})


async def send_message_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: SendToAgent
) -> HostSDKResult | HostSDKRefusal:
    try:
        await service.send_message(
            request.target,
            request.content,
            caller,
            operation_key=request.operation_key,
            delivery=request.delivery,
        )
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    except MessageNotDeliveredError as error:
        return HostSDKRefusal(reason="not_delivered", detail=str(error))
    return SendDelivered()


async def send_message_mcp(
    service: HostCapabilityService, query: SendMessageQuery, caller: ExternalCaller
) -> SendDelivered:
    await service.send_message(
        query.to,
        query.content,
        caller,
        operation_key=query.operation_key,
        delivery=query.delivery,
    )
    return SendDelivered()


async def spawn_agent_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: SpawnAgent
) -> HostSDKResult | HostSDKRefusal:
    agent, alias = await service.spawn_agent(request, caller)
    return SpawnAccepted(agent=agent, alias=alias)


async def claim_alias_sdk(
    service: HostCapabilityService, caller: AgentCaller, _request: ClaimAlias
) -> HostSDKResult | HostSDKRefusal:
    try:
        alias = await service.claim_alias(caller.agent)
    except FleetAliasError as exc:
        return HostSDKRefusal(reason="alias_unavailable", detail=str(exc))
    return AliasClaimed(alias=alias)


async def claim_alias_mcp(
    service: HostCapabilityService, query: ClaimAliasQuery, caller: ExternalCaller
) -> ClaimAliasResult:
    return await service.claim_alias_mcp(query, caller)


async def spawn_agent_mcp(
    service: HostCapabilityService, query: SpawnAgentQuery, caller: ExternalCaller
) -> SpawnAgentResult:
    return await service.spawn_agent(query, caller)


async def interrupt_agent_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: InterruptAgent
) -> HostSDKResult | HostSDKRefusal:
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


async def interrupt_agent_mcp(
    service: HostCapabilityService, query: InterruptAgentQuery, caller: ExternalCaller
) -> InterruptAgentResult:
    return await service.interrupt_agent(
        query.agent,
        caller,
        message=query.message,
        operation_key=query.operation_key,
    )


async def create_schedule_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: CreateSchedule
) -> HostSDKResult | HostSDKRefusal:
    try:
        row = await service.create_schedule(schedule_spec(request), creator=caller.agent)
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    return ScheduleWritten(row=sdk_schedule_row(row))


async def create_schedule_mcp(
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


async def create_schedule_local_mcp(
    service: HostCapabilityService, query: CreateLocalScheduleQuery, caller: ExternalCaller
) -> CapabilityScheduleRow:
    spec = ScheduleSpec(
        name=query.name,
        trigger_kind=query.trigger_kind,
        message=query.message,
        script=query.script,
        target=query.target_agent,
        run_at=query.run_at,
        cron_expr=query.cron_expr,
        interval_seconds=query.interval_seconds,
        timezone=query.timezone,
        timeout_seconds=query.timeout_seconds,
        description=query.description,
        enabled=query.enabled,
    )
    row = await service.create_schedule(
        spec, creator=None, external=caller.caller, allow_script=True
    )
    return CapabilityScheduleRow.model_validate(row)


async def manage_schedule_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ManageSchedule
) -> HostSDKResult | HostSDKRefusal:
    try:
        row = await service.manage_schedule(
            request.schedule_id, request.operation, caller=caller.agent
        )
    except ScheduleNotFoundError:
        return HostSDKRefusal(reason="schedule_not_found")
    fields = {name: value for name, value in row.items() if name != "action"}
    return ScheduleWritten(row=sdk_schedule_row(fields))


async def manage_schedule_mcp(
    service: HostCapabilityService, query: ManageScheduleQuery, _caller: ExternalCaller
) -> CapabilityScheduleActionRow:
    row = await service.manage_schedule(query.schedule_id, query.action, caller=None)
    return CapabilityScheduleActionRow.model_validate(row)


async def list_schedules_sdk(
    service: HostCapabilityService, caller: AgentCaller, _request: ReadScheduleDirectory
) -> HostSDKResult | HostSDKRefusal:
    rows = await service.list_schedules(caller.agent)
    return ScheduleDirectoryRead(rows=tuple(sdk_schedule_row(row) for row in rows))


async def list_schedules_mcp(
    service: HostCapabilityService, _query: ListSchedulesQuery, _caller: ExternalCaller
) -> ScheduleListResult:
    rows = await service.list_schedules(None)
    return ScheduleListResult(
        schedules=tuple(CapabilityScheduleRow.model_validate(row) for row in rows)
    )


async def get_schedule_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ReadScheduleDetails
) -> HostSDKResult | HostSDKRefusal:
    try:
        row = await service.get_schedule(request.schedule_id, caller.agent)
    except ScheduleNotFoundError:
        return HostSDKRefusal(reason="schedule_not_found")
    return ScheduleDirectoryRead(rows=(sdk_schedule_row(row),))


async def get_schedule_mcp(
    service: HostCapabilityService, query: GetScheduleQuery, _caller: ExternalCaller
) -> CapabilityScheduleRow:
    row = await service.get_schedule(query.schedule_id, None)
    return CapabilityScheduleRow.model_validate(row)


async def search_memory_sdk(
    service: HostCapabilityService, _caller: AgentCaller, request: SearchMemory
) -> HostSDKResult | HostSDKRefusal:
    try:
        rows = await service.memory_search(
            request.query,
            k=request.k,
            purpose=request.purpose,
            deadline_s=request.deadline_seconds,
        )
    except TimeoutError:
        # The search logged it; to the SDK an unanswered search is one without hits.
        rows = []
    return MemorySearchRead(hits=memory_hits(rows, k=request.k))


async def search_memory_mcp(
    service: HostCapabilityService, query: MemorySearchQuery, _caller: ExternalCaller
) -> MemorySearchResult:
    rows = await service.memory_search(query.query, k=query.k)
    return MemorySearchResult(query=query.query, results=tuple(rows))


async def read_memory_mcp(
    service: HostCapabilityService, query: MemoryReadQuery, _caller: ExternalCaller
) -> MemoryReadResult:
    row = await service.memory_read(query.path)
    return MemoryReadResult.model_validate(row)


async def send_from_schedule_sdk(
    service: HostCapabilityService, caller: ScheduleProcessCaller, request: SendFromSchedule
) -> HostSDKResult | HostSDKRefusal:
    try:
        await service.send_from_schedule(
            request.target, request.content, request.operation_key, caller
        )
    except UnknownAgentError:
        return HostSDKRefusal(reason="unknown_alias")
    except MessageNotDeliveredError as error:
        return HostSDKRefusal(reason="not_delivered", detail=str(error))
    return SendDelivered()


async def identity_sdk(
    caller: AgentCaller,
    _request: IdentifyCaller,
) -> HostSDKResult | HostSDKRefusal:
    if caller.workspace is None or caller.alias_for is None:
        raise RuntimeError("Caller identity is unavailable")
    return CallerIdentity(
        agent=caller.agent,
        workspace=caller.workspace,
        alias=caller.alias_for(caller.agent),
    )


async def ask_user_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: AskUser
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_questions:
        return HostSDKRefusal(reason="unauthorized")
    ids = await service.ask_user(caller.agent, request.body, request.operation_key)
    return QuestionsAsked(ids=ids)


async def close_user_question_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: CloseUserQuestion
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_questions:
        return HostSDKRefusal(reason="unauthorized")
    try:
        await service.close_user_question(caller.agent, request.id)
    except KeyError:
        return HostSDKRefusal(reason="question_not_found")
    return QuestionClosed()


async def set_steps_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: SetSteps
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_steps:
        return HostSDKRefusal(reason="unauthorized")
    snapshot = await service.apply_steps(caller.agent, request.steps, request.goal)
    return StepsUpdatedResult(snapshot=snapshot)


async def set_label_mcp(
    service: HostCapabilityService, query: SetLabelQuery, caller: ExternalCaller
) -> SetLabelResult:
    return await service.set_label(query, caller)


async def get_inbox_mcp(
    service: HostCapabilityService, query: GetInboxQuery, caller: ExternalCaller
) -> InboxPageResult:
    return await service.get_inbox(query, caller)


async def ack_inbox_mcp(
    service: HostCapabilityService, query: AckInboxQuery, caller: ExternalCaller
) -> InboxAckResult:
    return await service.ack_inbox(query, caller)


async def display_to_user_mcp(
    service: HostCapabilityService, query: DisplayToUserQuery, caller: ExternalCaller
) -> DisplayToUserResult:
    return await service.display_to_user(query, caller)


async def ask_mcp(
    service: HostCapabilityService, query: AskQuery, caller: ExternalCaller
) -> AskQuestionsResult:
    return await service.ask(query, caller)


async def close_question_mcp(
    service: HostCapabilityService, query: CloseQuestionQuery, caller: ExternalCaller
) -> CloseQuestionResult:
    return await service.close_question(query, caller)


async def list_open_questions_mcp(
    service: HostCapabilityService, query: ListOpenQuestionsQuery, caller: ExternalCaller
) -> OpenQuestionsResult:
    return await service.list_open_questions(query, caller)


async def set_steps_mcp(
    service: HostCapabilityService, query: SetStepsQuery, caller: ExternalCaller
) -> StepsResult:
    return await service.set_steps(query, caller)


async def allocate_shell_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: AllocateShellSession
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_shells:
        return HostSDKRefusal(reason="unavailable")
    return await service.allocate_shell(request, caller)


async def renew_shell_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: RenewShellSession
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_shells:
        return HostSDKRefusal(reason="unavailable")
    return await service.renew_shell(request, caller)


async def release_shell_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ReleaseShellSession
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_shells:
        return HostSDKRefusal(reason="unavailable")
    await service.release_shell(request, caller)
    return ShellSessionReleased()


async def list_shells_sdk(
    service: HostCapabilityService, caller: AgentCaller, _request: ListShellSessions
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_shells:
        return HostSDKRefusal(reason="unavailable")
    return await service.list_shells(caller)


async def complete_background_shell_sdk(
    service: HostCapabilityService,
    caller: AgentCaller | DetachedShellCaller,
    request: CompleteBackgroundShell,
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_shells:
        return HostSDKRefusal(reason="unavailable")
    if isinstance(caller, DetachedShellCaller) and (
        caller.agent is None or caller.completion_token is None
    ):
        return HostSDKRefusal(reason="unauthorized")
    delivered = await service.complete_background_shell(request, caller)
    return BackgroundShellCompleted(delivered=delivered)


async def record_model_call_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: RecordModelCall
) -> HostSDKResult | HostSDKRefusal:
    await service.record_model_call(caller.agent, request.call)
    return ModelCallRecorded()


async def restart_self_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: RestartSelf
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_restart:
        return HostSDKRefusal(reason="unauthorized")
    await service.restart_self(request, caller)
    return RestartQueued()


async def self_timeline_sdk(
    service: HostCapabilityService, caller: AgentCaller, request: ReadSelfTimeline
) -> HostSDKResult | HostSDKRefusal:
    if not service.supports_timeline:
        return HostSDKRefusal(reason="unavailable")
    return SelfTimelineRead(page=await service.read_self_timeline(request, caller))
