# meiva:note
# The user capability family: the user HTTP operations share the capability table's
# operation rows, strict request contracts, principal rule and authorization placement. The host
# root supplies an `UserAccess` port with the existing effect owners; `UserOperations`
# adds the service methods the user binding rows dispatch. Only an `UserCaller` principal
# is admitted; an agent, schedule process or external MCP caller is refused.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from loguru import logger
from pydantic import BaseModel

from base.api_contracts.host.agent_roster import RosterAgent
from base.api_contracts.host.create_agent import CreateAgentSubmission
from base.api_contracts.host.status import HostUsageRequest
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    one_per_key,
    roster_freshness,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    effective_label,
    write_label,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    ChatViewSubmission,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_attachments import (
    AttachmentSend,
)
from meiva_meta_harness.browser_http.contracts.attention import AttentionFocusIn
from meiva_meta_harness.browser_http.contracts.fleet_activity import FleetActivityQuery
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleLogsQuery,
    HostScheduleRunsQuery,
    HostScheduleTarget,
)
from meiva_meta_harness.domain.to_user.host_workspace import HostWorkspaceRead
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    AttachmentPart,
    AttachmentRequest,
)

from ..callers import UserCaller
from .contracts import (
    AgentSend,
    JSONAnswer,
    LabelResult,
    NestResult,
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
    user_json,
)

type LocalRoster = list[tuple[RosterAgent, dict[str, object]]]
type ScheduleAction = Literal["get", "start", "stop", "run_now", "delete"]
type FilesAction = Literal["workspace_document", "workspace_files", "attachment"]


class UserRosterSource(Protocol):
    async def __call__(self) -> LocalRoster: ...


class UserHostSchedules(Protocol):
    async def list_schedules(self) -> JSONAnswer: ...

    async def apply_target(
        self, action: ScheduleAction, target: HostScheduleTarget
    ) -> JSONAnswer: ...

    async def list_runs(self, query: HostScheduleRunsQuery) -> JSONAnswer: ...

    async def read_logs(self, query: HostScheduleLogsQuery) -> JSONAnswer: ...


@dataclass(slots=True)
class UserLabels:
    """The configured label used when the Agent has no explicit label."""

    birth: Callable[[UUID], str | None] = lambda _agent: None


def _missing(action: str) -> RuntimeError:
    return RuntimeError(f"User operation {action} is not configured on this host")


@dataclass(slots=True)
class UserAccess:
    """The host root's effect handles for user operations."""

    writes: HostLocalWrites | None = None
    require_agent: Callable[[UUID], UUID] | None = None
    labels: UserLabels | None = None
    nest: Callable[[UUID, UUID | None], Awaitable[None]] | None = None
    fork: Callable[[UserFork], Awaitable[JSONAnswer]] | None = None
    roster: UserRosterSource | None = None
    peer_roster: (
        Callable[
            [],
            Awaitable[tuple[dict[str, tuple[RosterAgent, ...]], set[str]]],
        ]
        | None
    ) = None
    timeline: Callable[[UserTimelinePage], Awaitable[JSONAnswer]] | None = None
    send_message: Callable[[UserSubmit], Awaitable[JSONAnswer]] | None = None
    activity: Callable[[UserActivityQuery], Awaitable[JSONAnswer]] | None = None
    questions: (
        Callable[
            [str, UserAgentTarget | UserAnswerQuestions, UUID],
            Awaitable[JSONAnswer],
        ]
        | None
    ) = None
    steps: Callable[[UserAgentTarget, UUID], Awaitable[JSONAnswer]] | None = None
    commands: Callable[[UserCommandsQuery, UUID | None], Awaitable[JSONAnswer]] | None = None
    files: Callable[[FilesAction, BaseModel, UUID], Awaitable[JSONAnswer]] | None = None
    write_view: Callable[[str, ChatViewSubmission, UUID], Awaitable[JSONAnswer]] | None = None
    local_send: Callable[[AgentSend], Awaitable[JSONAnswer]] | None = None
    attention_focus: Callable[[AttentionFocusIn], Awaitable[JSONAnswer]] | None = None
    host_schedules: UserHostSchedules | None = None
    fleet_activity: Callable[[FleetActivityQuery], Awaitable[JSONAnswer]] | None = None
    balances: Callable[[], Awaitable[JSONAnswer]] | None = None
    balances_refresh: Callable[[], Awaitable[JSONAnswer]] | None = None
    usage: Callable[[HostUsageRequest], Awaitable[JSONAnswer]] | None = None
    create_agent_options: Callable[[], Awaitable[JSONAnswer]] | None = None
    create_agent: Callable[[CreateAgentSubmission], Awaitable[JSONAnswer]] | None = None


def _merge_roster(
    local: list[tuple[RosterAgent, dict[str, object]]],
    peers: dict[str, tuple[RosterAgent, ...]],
) -> list[dict[str, object]]:
    claims: LocalRoster = list(local)
    claims += [(row, {}) for rows in peers.values() for row in rows]
    return [
        {**details, **row.model_dump(mode="json")}
        for row, details in one_per_key(
            claims,
            key=lambda claim: claim[0].agent,
            freshness=lambda claim: roster_freshness(claim[0]),
            content=lambda claim: claim[0].model_dump_json(),
            what="Agent",
        )
    ]


class UserCapability:
    def __init__(self, access: UserAccess) -> None:
        self._access = access

    def _require_agent(self, agent: UUID) -> UUID:
        require = self._access.require_agent
        if require is None:
            raise _missing("agent check")
        return require(agent)

    def _writes(self) -> HostLocalWrites:
        writes = self._access.writes
        if writes is None:
            raise _missing("writes")
        return writes

    async def create_agent_options(self, caller: UserCaller, _request: UserEmpty) -> JSONAnswer:
        del caller
        read = self._access.create_agent_options
        if read is None:
            raise _missing("create-agent-options")
        return await read()

    async def create_agent(self, caller: UserCaller, request: CreateAgentSubmission) -> JSONAnswer:
        del caller
        create = self._access.create_agent
        if create is None:
            raise _missing("create-agent")
        return await create(request)

    async def roster(self, caller: UserCaller, _request: UserEmpty) -> JSONAnswer:
        del caller
        read = self._access.roster
        if read is None:
            raise _missing("roster")
        local = await read()
        if self._access.peer_roster is None:
            peers, failed = {}, set[str]()
        else:
            peers, failed = await self._access.peer_roster()
        payload: dict[str, object] = {
            "agents": _merge_roster(local, peers),
            "unavailable_hosts": sorted(failed),
        }
        return user_json(200, payload)

    async def timeline(self, caller: UserCaller, request: UserTimelinePage) -> JSONAnswer:
        del caller
        timeline = self._access.timeline
        if timeline is None:
            raise _missing("timeline")
        return await timeline(request)

    async def send_message(self, caller: UserCaller, request: UserSubmit) -> JSONAnswer:
        del caller
        send = self._access.send_message
        if send is None:
            raise _missing("send")
        return await send(request)

    async def activity(self, caller: UserCaller, request: UserActivityQuery) -> JSONAnswer:
        del caller
        activity = self._access.activity
        if activity is None:
            raise _missing("activity")
        return await activity(request)

    async def questions(self, caller: UserCaller, request: UserAgentTarget) -> JSONAnswer:
        del caller
        questions = self._access.questions
        if questions is None:
            raise _missing("questions")
        return await questions("questions", request, request.agent)

    async def answer_questions(
        self,
        caller: UserCaller,
        request: UserAnswerQuestions,
    ) -> JSONAnswer:
        del caller
        questions = self._access.questions
        if questions is None:
            raise _missing("answer_questions")
        return await questions("answer_questions", request, request.agent)

    async def steps(self, caller: UserCaller, request: UserAgentTarget) -> JSONAnswer:
        del caller
        steps = self._access.steps
        if steps is None:
            raise _missing("steps")
        return await steps(request, request.agent)

    async def label(self, caller: UserCaller, request: UserLabel) -> JSONAnswer:
        del caller
        writes = self._writes()
        labels = self._access.labels or UserLabels()
        agent = self._require_agent(request.agent)

        def write() -> str | None:
            with writes.local_turn_transaction(agent, write=True) as (conn, _):
                _ = write_label(conn, request.label)
                return effective_label(conn, labels.birth(agent))

        label = await asyncio.to_thread(write)
        logger.info(
            "[{label}] {body}",
            label="user",
            event="label_change",
            body=f"Agent {agent} label set by the user",
            agent_id=str(agent),
            source="user",
        )
        return user_json(200, LabelResult(agent=agent, label=label).model_dump(mode="json"))

    async def nest(self, caller: UserCaller, request: UserNest) -> JSONAnswer:
        del caller
        nest = self._access.nest
        if nest is None:
            raise _missing("nest")
        agent = self._require_agent(request.agent)
        # Only this: a cycle through other Agents can also form by two writes on two Hosts, so
        # reading the links is what has to deal with one.
        if request.nested_under == agent:
            raise ValueError("an Agent cannot be nested under itself")
        await nest(agent, request.nested_under)
        logger.info(
            "[{label}] {body}",
            label="user",
            event="nest_change",
            body=f"Agent {agent} nesting set by the user",
            agent_id=str(agent),
            source="user",
        )
        result = NestResult(agent=agent, nested_under=request.nested_under)
        return user_json(200, result.model_dump(mode="json"))

    async def fork(self, caller: UserCaller, request: UserFork) -> JSONAnswer:
        del caller
        fork = self._access.fork
        if fork is None:
            raise _missing("fork")
        return await fork(request)

    async def commands(self, caller: UserCaller, request: UserCommandsQuery) -> JSONAnswer:
        del caller
        commands = self._access.commands
        if commands is None:
            raise _missing("commands")
        return await commands(request, request.agent)

    async def files(
        self,
        action: FilesAction,
        caller: UserCaller,
        request: BaseModel,
    ) -> JSONAnswer:
        del caller
        files = self._access.files
        if files is None:
            raise _missing(action)
        agent = user_request_agent(request)
        if agent is None:
            raise ValueError(f"user {action} names no Agent")
        return await files(action, request, agent)

    async def workspace_document(self, caller: UserCaller, request: BaseModel) -> JSONAnswer:
        return await self.files("workspace_document", caller, request)

    async def workspace_files(self, caller: UserCaller, request: BaseModel) -> JSONAnswer:
        return await self.files("workspace_files", caller, request)

    async def attachment(self, caller: UserCaller, request: BaseModel) -> JSONAnswer:
        return await self.files("attachment", caller, request)

    async def write_view(
        self,
        action: str,
        caller: UserCaller,
        request: ChatViewSubmission,
    ) -> JSONAnswer:
        del caller
        write = self._access.write_view
        if write is None:
            raise _missing(action)
        if request.command.action != action:
            raise ValueError("user view change differs from its scoped action")
        return await write(action, request, request.agent)

    async def local_send(self, caller: UserCaller, request: AgentSend) -> JSONAnswer:
        del caller
        send = self._access.local_send
        if send is None:
            raise _missing("send")
        return await send(request)

    async def attention_focus(self, caller: UserCaller, request: AttentionFocusIn) -> JSONAnswer:
        del caller
        focus = self._access.attention_focus
        if focus is None:
            raise _missing("attention-focus")
        return await focus(request)

    async def host_schedule_list(self, caller: UserCaller, _request: UserEmpty) -> JSONAnswer:
        del caller
        schedules = self._access.host_schedules
        if schedules is None:
            raise _missing("host-schedules")
        return await schedules.list_schedules()

    async def host_schedule_target(
        self,
        action: ScheduleAction,
        caller: UserCaller,
        request: HostScheduleTarget,
    ) -> JSONAnswer:
        del caller
        schedules = self._access.host_schedules
        if schedules is None:
            raise _missing("host-schedules")
        return await schedules.apply_target(action, request)

    async def host_schedule_runs(
        self,
        caller: UserCaller,
        request: HostScheduleRunsQuery,
    ) -> JSONAnswer:
        del caller
        schedules = self._access.host_schedules
        if schedules is None:
            raise _missing("host-schedules")
        return await schedules.list_runs(request)

    async def host_schedule_logs(
        self,
        caller: UserCaller,
        request: HostScheduleLogsQuery,
    ) -> JSONAnswer:
        del caller
        schedules = self._access.host_schedules
        if schedules is None:
            raise _missing("host-schedules")
        return await schedules.read_logs(request)

    async def fleet_activity(
        self,
        caller: UserCaller,
        request: FleetActivityQuery,
    ) -> JSONAnswer:
        del caller
        reader = self._access.fleet_activity
        if reader is None:
            raise _missing("fleet-activity")
        return await reader(request)

    async def balances(self, caller: UserCaller, _request: UserEmpty) -> JSONAnswer:
        del caller
        balances = self._access.balances
        if balances is None:
            raise _missing("balances")
        return await balances()

    async def balances_refresh(self, caller: UserCaller, _request: UserEmpty) -> JSONAnswer:
        del caller
        refresh = self._access.balances_refresh
        if refresh is None:
            raise _missing("balances/refresh")
        return await refresh()

    async def usage(self, caller: UserCaller, request: HostUsageRequest) -> JSONAnswer:
        del caller
        usage = self._access.usage
        if usage is None:
            raise _missing("usage")
        return await usage(request)


class UserOperations:
    _user: UserCapability

    async def user_create_agent_options(self, caller: UserCaller, request: UserEmpty) -> JSONAnswer:
        return await self._user.create_agent_options(caller, request)

    async def user_create_agent(
        self,
        caller: UserCaller,
        request: CreateAgentSubmission,
    ) -> JSONAnswer:
        return await self._user.create_agent(caller, request)

    async def user_roster(self, caller: UserCaller, request: UserEmpty) -> JSONAnswer:
        return await self._user.roster(caller, request)

    async def user_timeline(self, caller: UserCaller, request: UserTimelinePage) -> JSONAnswer:
        return await self._user.timeline(caller, request)

    async def user_send_message(self, caller: UserCaller, request: UserSubmit) -> JSONAnswer:
        return await self._user.send_message(caller, request)

    async def user_activity(self, caller: UserCaller, request: UserActivityQuery) -> JSONAnswer:
        return await self._user.activity(caller, request)

    async def user_questions(self, caller: UserCaller, request: UserAgentTarget) -> JSONAnswer:
        return await self._user.questions(caller, request)

    async def user_answer_questions(
        self,
        caller: UserCaller,
        request: UserAnswerQuestions,
    ) -> JSONAnswer:
        return await self._user.answer_questions(caller, request)

    async def user_steps(self, caller: UserCaller, request: UserAgentTarget) -> JSONAnswer:
        return await self._user.steps(caller, request)

    async def user_label(self, caller: UserCaller, request: UserLabel) -> JSONAnswer:
        return await self._user.label(caller, request)

    async def user_nest(self, caller: UserCaller, request: UserNest) -> JSONAnswer:
        return await self._user.nest(caller, request)

    async def user_fork(self, caller: UserCaller, request: UserFork) -> JSONAnswer:
        return await self._user.fork(caller, request)

    async def user_slash_commands(
        self,
        caller: UserCaller,
        request: UserCommandsQuery,
    ) -> JSONAnswer:
        return await self._user.commands(caller, request)

    async def user_workspace_document(self, caller: UserCaller, request: BaseModel) -> JSONAnswer:
        return await self._user.workspace_document(caller, request)

    async def user_workspace_files(self, caller: UserCaller, request: BaseModel) -> JSONAnswer:
        return await self._user.workspace_files(caller, request)

    async def user_attachment(self, caller: UserCaller, request: BaseModel) -> JSONAnswer:
        return await self._user.attachment(caller, request)

    async def user_write_view(self, caller: UserCaller, request: ChatViewSubmission) -> JSONAnswer:
        action = request.command.action
        return await self._user.write_view(action, caller, request)

    async def user_local_send(self, caller: UserCaller, request: AgentSend) -> JSONAnswer:
        return await self._user.local_send(caller, request)

    async def user_attention_focus(
        self,
        caller: UserCaller,
        request: AttentionFocusIn,
    ) -> JSONAnswer:
        return await self._user.attention_focus(caller, request)

    async def user_host_schedule_list(self, caller: UserCaller, request: UserEmpty) -> JSONAnswer:
        return await self._user.host_schedule_list(caller, request)

    async def user_host_schedule_target(
        self,
        action: ScheduleAction,
        caller: UserCaller,
        request: HostScheduleTarget,
    ) -> JSONAnswer:
        return await self._user.host_schedule_target(action, caller, request)

    async def user_host_schedule_runs(
        self,
        caller: UserCaller,
        request: HostScheduleRunsQuery,
    ) -> JSONAnswer:
        return await self._user.host_schedule_runs(caller, request)

    async def user_host_schedule_logs(
        self,
        caller: UserCaller,
        request: HostScheduleLogsQuery,
    ) -> JSONAnswer:
        return await self._user.host_schedule_logs(caller, request)

    async def user_fleet_activity(
        self,
        caller: UserCaller,
        request: FleetActivityQuery,
    ) -> JSONAnswer:
        return await self._user.fleet_activity(caller, request)

    async def user_balances(self, caller: UserCaller, request: UserEmpty) -> JSONAnswer:
        return await self._user.balances(caller, request)

    async def user_balances_refresh(self, caller: UserCaller, request: UserEmpty) -> JSONAnswer:
        return await self._user.balances_refresh(caller, request)

    async def user_usage(self, caller: UserCaller, request: HostUsageRequest) -> JSONAnswer:
        return await self._user.usage(caller, request)


def user_endpoint(access: UserAccess) -> UserOperations:
    endpoint = UserOperations()
    endpoint._user = UserCapability(access)
    return endpoint


def user_refusal(caller: object) -> JSONAnswer | None:
    if isinstance(caller, UserCaller):
        return None
    return user_json(403, {"error": "user principal required"})


async def invoke_user(
    service: UserOperations,
    caller: object,
    binding_action: str | None,
    binding_request: type[BaseModel],
    binding_call: Callable[
        [UserOperations, UserCaller, BaseModel],
        Awaitable[JSONAnswer],
    ],
    raw: bytes,
    *,
    expected_agent: UUID | None = None,
) -> JSONAnswer:
    refused = user_refusal(caller)
    if refused is not None:
        return refused
    if not isinstance(caller, UserCaller):
        raise TypeError("An admitted user operation requires a user caller")
    request = binding_request.model_validate_json(raw)
    target = user_request_agent(request)
    if expected_agent is not None and (target is None or target != expected_agent):
        raise ValueError(f"user {binding_action or 'request'} targets a different Agent")
    return await binding_call(service, caller, request)


def user_request_agent(request: BaseModel) -> UUID | None:
    inner: BaseModel = request
    if isinstance(request, UserAttachmentRequest):
        inner = request.root
    if isinstance(
        inner,
        (
            UserAgentTarget,
            UserSubmit,
            UserTimelinePage,
            AgentSend,
            ChatViewSubmission,
            HostWorkspaceRead,
            AttachmentSend,
            AttachmentPart,
            AttachmentRequest,
        ),
    ):
        return inner.agent
    if isinstance(inner, UserCommandsQuery):
        return inner.agent
    return None


def user_payload(request: BaseModel) -> bytes:
    inner: BaseModel = request
    if isinstance(request, UserAttachmentRequest):
        inner = request.root
    return inner.model_dump_json(exclude_unset=True).encode()
