# meiva:note
# The operator capability family: the operator HTTP operations share the capability table's
# operation rows, strict request contracts, principal rule and authorization placement. The host
# root supplies an `OperatorAccess` port with the existing effect owners; `OperatorOperations`
# adds the service methods the operator binding rows dispatch. Only an `OperatorCaller` principal
# is admitted; an agent, schedule process or external MCP caller is refused.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from loguru import logger
from pydantic import BaseModel

from base.agents.inbox.host_write import OriginPrincipal
from base.agents.to_user.host_workspace import HostWorkspaceRead
from base.agents.upload_delivery.host_attachments import AttachmentPart, AttachmentRequest
from base.api_contracts.agent_roster import RosterAgent
from base.api_contracts.status import HostUsageRequest
from base.api_contracts.web.attention import AttentionFocusIn
from base.api_contracts.web.schedules import (
    HostScheduleLogsQuery,
    HostScheduleRunsQuery,
    HostScheduleTarget,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites

from ...peer.agent_label import effective_label, write_label
from ...peer.chat_view import ChatViewSubmission
from ...peer.operator_attachments import AttachmentSend
from ..callers import OperatorAuthorize, OperatorCaller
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
    OperatorScopedWatch,
    OperatorSubmit,
    OperatorTimelinePage,
    OperatorTimelineRequest,
    operator_json,
)

type LocalRoster = tuple[list[tuple[RosterAgent, dict[str, object]]], list[str]]
type ScheduleAction = Literal["get", "start", "stop", "run_now", "delete"]
type FilesAction = Literal["workspace_document", "workspace_files", "attachment"]


class OperatorRosterSource(Protocol):
    async def __call__(
        self,
    ) -> tuple[list[tuple[RosterAgent, dict[str, object]]], list[str]]: ...


class OperatorHostSchedules(Protocol):
    async def list_schedules(self) -> JSONAnswer: ...

    async def apply_target(
        self, action: ScheduleAction, target: HostScheduleTarget
    ) -> JSONAnswer: ...

    async def list_runs(self, query: HostScheduleRunsQuery) -> JSONAnswer: ...

    async def read_logs(self, query: HostScheduleLogsQuery) -> JSONAnswer: ...


@dataclass(slots=True)
class OperatorLabels:
    """What an operator label write needs beside the Agent database: its birth label and the
    step that republishes the Agent's cluster summary after the write."""

    birth: Callable[[UUID], str | None] = lambda _agent: None
    published: Callable[[UUID], None] = lambda _agent: None


def _missing(action: str) -> RuntimeError:
    return RuntimeError(f"Operator operation {action} is not configured on this host")


@dataclass(slots=True)
class OperatorAccess:
    """The host root's effect handles for operator operations."""

    writes: HostLocalWrites | None = None
    local_principal: OriginPrincipal | None = None
    require_agent: Callable[[UUID], UUID] | None = None
    labels: OperatorLabels | None = None
    on_timeline_changed: Callable[[UUID], None] | None = None
    roster: OperatorRosterSource | None = None
    peer_roster: (
        Callable[
            [],
            Awaitable[tuple[dict[str, tuple[RosterAgent, ...]], set[str]]],
        ]
        | None
    ) = None
    timeline: (
        Callable[[OperatorTimelinePage, OperatorAuthorize | None], Awaitable[JSONAnswer]] | None
    ) = None
    watch_timeline: (
        Callable[[OperatorScopedWatch, OperatorAuthorize], Awaitable[JSONAnswer]] | None
    ) = None
    send_message: (
        Callable[[OperatorSubmit, OperatorAuthorize | None], Awaitable[JSONAnswer]] | None
    ) = None
    activity: (
        Callable[[OperatorActivityQuery, OperatorAuthorize | None], Awaitable[JSONAnswer]] | None
    ) = None
    history: Callable[[OperatorHistory], Awaitable[JSONAnswer]] | None = None
    questions: (
        Callable[
            [str, OperatorAgentTarget | OperatorAnswerQuestions, UUID, OperatorAuthorize],
            Awaitable[JSONAnswer],
        ]
        | None
    ) = None
    steps: (
        Callable[[OperatorAgentTarget, UUID, OperatorAuthorize], Awaitable[JSONAnswer]] | None
    ) = None
    commands: Callable[[OperatorCommandsQuery, UUID | None], Awaitable[JSONAnswer]] | None = None
    files: (
        Callable[[FilesAction, BaseModel, UUID, OperatorAuthorize], Awaitable[JSONAnswer]] | None
    ) = None
    write_view: (
        Callable[[str, ChatViewSubmission, UUID, OperatorAuthorize], Awaitable[JSONAnswer]] | None
    ) = None
    local_send: Callable[[AgentSend], Awaitable[JSONAnswer]] | None = None
    live_roster: Callable[[OperatorLiveRosterQuery], Awaitable[JSONAnswer]] | None = None
    attention_focus: Callable[[AttentionFocusIn], Awaitable[JSONAnswer]] | None = None
    host_schedules: OperatorHostSchedules | None = None
    status: Callable[[], Awaitable[JSONAnswer]] | None = None
    balances: Callable[[], Awaitable[JSONAnswer]] | None = None
    usage: Callable[[HostUsageRequest], Awaitable[JSONAnswer]] | None = None


def _merge_roster(
    local: list[tuple[RosterAgent, dict[str, object]]],
    peers: dict[str, tuple[RosterAgent, ...]],
) -> list[dict[str, object]]:
    seen = {row.agent for row, _ in local}
    agents: list[dict[str, object]] = [
        {**details, **row.model_dump(mode="json")} for row, details in local
    ]
    for node in sorted(peers):
        for row in peers[node]:
            if row.agent not in seen:
                seen.add(row.agent)
                agents.append(row.model_dump(mode="json"))
    return agents


class OperatorCapability:
    def __init__(self, access: OperatorAccess) -> None:
        self._access = access

    def _require_authorize(self, authorize: OperatorAuthorize | None) -> OperatorAuthorize:
        if authorize is None:
            raise PermissionError("An operator operation on an Agent requires its host scope")
        return authorize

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

    async def roster(
        self, caller: OperatorCaller, _request: OperatorEmpty, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        del caller, authorize
        read = self._access.roster
        if read is None:
            raise _missing("roster")
        local, archived = await read()
        if self._access.peer_roster is None:
            peers, failed = {}, set[str]()
        else:
            peers, failed = await self._access.peer_roster()
        payload: dict[str, object] = {"agents": _merge_roster(local, peers)}
        if archived:
            payload["archived_agents"] = archived
        if failed:
            payload["incomplete_nodes"] = sorted(failed)
        return operator_json(200, payload)

    async def timeline(
        self,
        caller: OperatorCaller,
        request: OperatorTimelineRequest,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller
        inner = request.root
        if isinstance(inner, OperatorScopedWatch):
            watch = self._access.watch_timeline
            if watch is None:
                raise _missing("timeline watch")
            return await watch(inner, self._require_authorize(authorize))
        timeline = self._access.timeline
        if timeline is None:
            raise _missing("timeline")
        return await timeline(inner, authorize)

    async def send_message(
        self,
        caller: OperatorCaller,
        request: OperatorSubmit,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller
        send = self._access.send_message
        if send is None:
            raise _missing("send")
        return await send(request, authorize)

    async def activity(
        self,
        caller: OperatorCaller,
        request: OperatorActivityQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller
        activity = self._access.activity
        if activity is None:
            raise _missing("activity")
        return await activity(request, authorize)

    async def history(
        self, caller: OperatorCaller, request: OperatorHistory, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        del caller, authorize
        history = self._access.history
        if history is None:
            raise _missing("history")
        return await history(request)

    async def questions(
        self,
        caller: OperatorCaller,
        request: OperatorAgentTarget,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller
        questions = self._access.questions
        if questions is None:
            raise _missing("questions")
        return await questions(
            "questions", request, request.agent, self._require_authorize(authorize)
        )

    async def answer_questions(
        self,
        caller: OperatorCaller,
        request: OperatorAnswerQuestions,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller
        questions = self._access.questions
        if questions is None:
            raise _missing("answer_questions")
        return await questions(
            "answer_questions", request, request.agent, self._require_authorize(authorize)
        )

    async def steps(
        self,
        caller: OperatorCaller,
        request: OperatorAgentTarget,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller
        steps = self._access.steps
        if steps is None:
            raise _missing("steps")
        return await steps(request, request.agent, self._require_authorize(authorize))

    async def label(
        self,
        caller: OperatorCaller,
        request: OperatorLabel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller
        writes = self._writes()
        labels = self._access.labels or OperatorLabels()
        agent = self._require_agent(request.agent)
        authorize = self._require_authorize(authorize)

        def write() -> str | None:
            with writes.local_turn_transaction(agent, write=True, authorize=authorize) as (conn, _):
                _ = write_label(conn, request.label)
                return effective_label(conn, labels.birth(agent))

        label = await asyncio.to_thread(write)
        await asyncio.to_thread(labels.published, agent)
        logger.info(
            "[{label}] {body}",
            label="operator",
            event="label_change",
            body=f"Agent {agent} label set by the operator",
            agent_id=str(agent),
            source="operator",
        )
        return operator_json(200, {"agent": str(agent), "label": label})

    async def commands(
        self,
        caller: OperatorCaller,
        request: OperatorCommandsQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller, authorize
        commands = self._access.commands
        if commands is None:
            raise _missing("commands")
        return await commands(request, request.agent)

    async def files(
        self,
        action: FilesAction,
        caller: OperatorCaller,
        request: BaseModel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller
        files = self._access.files
        if files is None:
            raise _missing(action)
        agent = operator_request_agent(request)
        if agent is None:
            raise ValueError(f"operator {action} names no Agent")
        return await files(action, request, agent, self._require_authorize(authorize))

    async def workspace_document(
        self,
        caller: OperatorCaller,
        request: BaseModel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self.files("workspace_document", caller, request, authorize)

    async def workspace_files(
        self,
        caller: OperatorCaller,
        request: BaseModel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self.files("workspace_files", caller, request, authorize)

    async def attachment(
        self,
        caller: OperatorCaller,
        request: BaseModel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self.files("attachment", caller, request, authorize)

    async def write_view(
        self,
        action: str,
        caller: OperatorCaller,
        request: ChatViewSubmission,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller
        write = self._access.write_view
        if write is None:
            raise _missing(action)
        if request.command.action != action:
            raise ValueError("operator view change differs from its scoped action")
        return await write(action, request, request.agent, self._require_authorize(authorize))

    async def local_send(
        self, caller: OperatorCaller, request: AgentSend, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        del caller, authorize
        send = self._access.local_send
        if send is None:
            raise _missing("send")
        return await send(request)

    async def live_roster(
        self,
        caller: OperatorCaller,
        request: OperatorLiveRosterQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller, authorize
        live = self._access.live_roster
        if live is None:
            raise _missing("operator-live-agents")
        return await live(request)

    async def attention_focus(
        self,
        caller: OperatorCaller,
        request: AttentionFocusIn,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller, authorize
        focus = self._access.attention_focus
        if focus is None:
            raise _missing("attention-focus")
        return await focus(request)

    async def host_schedule_list(
        self, caller: OperatorCaller, _request: OperatorEmpty, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        del caller, authorize
        schedules = self._access.host_schedules
        if schedules is None:
            raise _missing("host-schedules")
        return await schedules.list_schedules()

    async def host_schedule_target(
        self,
        action: ScheduleAction,
        caller: OperatorCaller,
        request: HostScheduleTarget,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller, authorize
        schedules = self._access.host_schedules
        if schedules is None:
            raise _missing("host-schedules")
        return await schedules.apply_target(action, request)

    async def host_schedule_runs(
        self,
        caller: OperatorCaller,
        request: HostScheduleRunsQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller, authorize
        schedules = self._access.host_schedules
        if schedules is None:
            raise _missing("host-schedules")
        return await schedules.list_runs(request)

    async def host_schedule_logs(
        self,
        caller: OperatorCaller,
        request: HostScheduleLogsQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller, authorize
        schedules = self._access.host_schedules
        if schedules is None:
            raise _missing("host-schedules")
        return await schedules.read_logs(request)

    async def status(
        self, caller: OperatorCaller, _request: OperatorEmpty, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        del caller, authorize
        status = self._access.status
        if status is None:
            raise _missing("status")
        return await status()

    async def balances(
        self, caller: OperatorCaller, _request: OperatorEmpty, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        del caller, authorize
        balances = self._access.balances
        if balances is None:
            raise _missing("balances")
        return await balances()

    async def usage(
        self,
        caller: OperatorCaller,
        request: HostUsageRequest,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        del caller, authorize
        usage = self._access.usage
        if usage is None:
            raise _missing("usage")
        return await usage(request)


class OperatorOperations:
    _operator: OperatorCapability

    async def operator_roster(
        self, caller: OperatorCaller, request: OperatorEmpty, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        return await self._operator.roster(caller, request, authorize)

    async def operator_timeline(
        self,
        caller: OperatorCaller,
        request: OperatorTimelineRequest,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.timeline(caller, request, authorize)

    async def operator_send_message(
        self,
        caller: OperatorCaller,
        request: OperatorSubmit,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.send_message(caller, request, authorize)

    async def operator_activity(
        self,
        caller: OperatorCaller,
        request: OperatorActivityQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.activity(caller, request, authorize)

    async def operator_history(
        self,
        caller: OperatorCaller,
        request: OperatorHistory,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.history(caller, request, authorize)

    async def operator_questions(
        self,
        caller: OperatorCaller,
        request: OperatorAgentTarget,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.questions(caller, request, authorize)

    async def operator_answer_questions(
        self,
        caller: OperatorCaller,
        request: OperatorAnswerQuestions,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.answer_questions(caller, request, authorize)

    async def operator_steps(
        self,
        caller: OperatorCaller,
        request: OperatorAgentTarget,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.steps(caller, request, authorize)

    async def operator_label(
        self,
        caller: OperatorCaller,
        request: OperatorLabel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.label(caller, request, authorize)

    async def operator_commands(
        self,
        caller: OperatorCaller,
        request: OperatorCommandsQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.commands(caller, request, authorize)

    async def operator_workspace_document(
        self,
        caller: OperatorCaller,
        request: BaseModel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.workspace_document(caller, request, authorize)

    async def operator_workspace_files(
        self,
        caller: OperatorCaller,
        request: BaseModel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.workspace_files(caller, request, authorize)

    async def operator_attachment(
        self,
        caller: OperatorCaller,
        request: BaseModel,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.attachment(caller, request, authorize)

    async def operator_write_view(
        self,
        caller: OperatorCaller,
        request: ChatViewSubmission,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        action = request.command.action
        return await self._operator.write_view(action, caller, request, authorize)

    async def operator_local_send(
        self,
        caller: OperatorCaller,
        request: AgentSend,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.local_send(caller, request, authorize)

    async def operator_live_roster(
        self,
        caller: OperatorCaller,
        request: OperatorLiveRosterQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.live_roster(caller, request, authorize)

    async def operator_attention_focus(
        self,
        caller: OperatorCaller,
        request: AttentionFocusIn,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.attention_focus(caller, request, authorize)

    async def operator_host_schedule_list(
        self, caller: OperatorCaller, request: OperatorEmpty, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        return await self._operator.host_schedule_list(caller, request, authorize)

    async def operator_host_schedule_target(
        self,
        action: ScheduleAction,
        caller: OperatorCaller,
        request: HostScheduleTarget,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.host_schedule_target(action, caller, request, authorize)

    async def operator_host_schedule_runs(
        self,
        caller: OperatorCaller,
        request: HostScheduleRunsQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.host_schedule_runs(caller, request, authorize)

    async def operator_host_schedule_logs(
        self,
        caller: OperatorCaller,
        request: HostScheduleLogsQuery,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.host_schedule_logs(caller, request, authorize)

    async def operator_status(
        self, caller: OperatorCaller, request: OperatorEmpty, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        return await self._operator.status(caller, request, authorize)

    async def operator_balances(
        self, caller: OperatorCaller, request: OperatorEmpty, authorize: OperatorAuthorize | None
    ) -> JSONAnswer:
        return await self._operator.balances(caller, request, authorize)

    async def operator_usage(
        self,
        caller: OperatorCaller,
        request: HostUsageRequest,
        authorize: OperatorAuthorize | None,
    ) -> JSONAnswer:
        return await self._operator.usage(caller, request, authorize)


def operator_endpoint(access: OperatorAccess) -> OperatorOperations:
    endpoint = OperatorOperations()
    endpoint._operator = OperatorCapability(access)
    return endpoint


def operator_refusal(caller: object) -> JSONAnswer | None:
    if isinstance(caller, OperatorCaller):
        return None
    return operator_json(403, {"error": "operator principal required"})


async def invoke_operator(
    service: OperatorOperations,
    caller: object,
    binding_action: str | None,
    binding_request: type[BaseModel],
    binding_call: Callable[
        [OperatorOperations, OperatorCaller, BaseModel, OperatorAuthorize | None],
        Awaitable[JSONAnswer],
    ],
    raw: bytes,
    authorize: OperatorAuthorize | None,
    *,
    expected_agent: UUID | None = None,
) -> JSONAnswer:
    refused = operator_refusal(caller)
    if refused is not None:
        return refused
    if not isinstance(caller, OperatorCaller):
        raise TypeError("An admitted operator operation requires an operator caller")
    request = binding_request.model_validate_json(raw)
    target = operator_request_agent(request)
    if expected_agent is not None and (target is None or target != expected_agent):
        raise ValueError(f"operator {binding_action or 'request'} targets a different Agent")
    return await binding_call(service, caller, request, authorize)


def operator_request_agent(request: BaseModel) -> UUID | None:
    inner: BaseModel = request
    if isinstance(request, (OperatorTimelineRequest, OperatorAttachmentRequest)):
        inner = request.root
    if isinstance(
        inner,
        (
            OperatorAgentTarget,
            OperatorSubmit,
            OperatorHistory,
            OperatorTimelinePage,
            AgentSend,
            ChatViewSubmission,
            HostWorkspaceRead,
            AttachmentSend,
            AttachmentPart,
            AttachmentRequest,
        ),
    ):
        return inner.agent
    if isinstance(inner, OperatorCommandsQuery):
        return inner.agent
    return None


def operator_payload(request: BaseModel) -> bytes:
    inner: BaseModel = request
    if isinstance(request, (OperatorTimelineRequest, OperatorAttachmentRequest)):
        inner = request.root
    return inner.model_dump_json(exclude_unset=True).encode()
