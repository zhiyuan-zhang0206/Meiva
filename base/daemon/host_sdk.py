"""Unix-socket client for Host capabilities."""

import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn
from uuid import UUID

from pydantic import (
    ValidationError,
)

from base.api_contracts.conversation.chat.user_delivery import (
    AgentStepsSnapshot,
    StepItemIn,
)
from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.questions.ask import AskBatch
from base.api_contracts.conversation.timeline.timeline_v4 import (
    TimelinePageV4,
)
from base.api_contracts.harness.arp.jsonl import CallUsage
from base.api_contracts.host.capabilities.agent.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
)
from base.api_contracts.host.capabilities.host_capability_wire import (
    HOST_SDK_FRAME_LIMIT,
    AliasClaimed,
    ClaimAlias,
    CreateSchedule,
    ManageSchedule,
    MemoryHit,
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
    HOST_SDK_RESPONSE,
    CallerIdentity,
    HostSDKRefusal,
    HostSDKRequest,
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
    ShellNotifyPolicy,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.results import (
    BackgroundShellCompleted,
    ShellSessionAllocated,
    ShellSessionReleased,
    ShellSessionRenewed,
    ShellSessionsListed,
)
from base.api_contracts.host.capabilities.schedule_capability import Schedule, ScheduleOperation
from base.host.env.agent_env import host_sdk_socket_from


class HostSDKError(RuntimeError): ...


class HostSDKTransportError(HostSDKError): ...


@dataclass(frozen=True, slots=True)
class HostSDKClient:
    path: Path

    def identity(self) -> CallerIdentity:
        reply = self._request(IdentifyCaller())
        if not isinstance(reply, CallerIdentity):
            raise HostSDKError("Node host SDK returned another response")
        return reply

    def spawn(self, request: SpawnAgent) -> SpawnAccepted:
        reply = self._request(request)
        if not isinstance(reply, SpawnAccepted):
            raise HostSDKError("Node host SDK returned another response")
        return reply

    def claim_alias(self) -> int:
        reply = self._request(ClaimAlias())
        if not isinstance(reply, AliasClaimed):
            raise HostSDKError("Node host SDK returned another response")
        return reply.alias

    def self_timeline(self, request: ReadSelfTimeline) -> TimelinePageV4:
        reply = self._request(request)
        if not isinstance(reply, SelfTimelineRead):
            raise HostSDKError("Agent Host SDK returned another response")
        return reply.page

    def send(
        self,
        target: UUID | int,
        content: str,
        *,
        operation_key: str,
        delivery: InboxDelivery | None = None,
    ) -> None:
        request = SendToAgent(
            target=target, operation_key=operation_key, content=content, delivery=delivery
        )
        try:
            reply = self._request(request)
        except HostSDKTransportError as exc:
            raise HostSDKError(
                f"{exc}: the message may have been delivered. Sending it again with "
                f"operation_key {operation_key!r} is safe."
            ) from exc
        if not isinstance(reply, SendDelivered):
            raise HostSDKError("Node host SDK returned another response")

    def ask(self, body: AskBatch, *, operation_key: str) -> list[int]:
        request = AskUser(body=body, operation_key=operation_key)
        try:
            reply = self._request(request)
        except HostSDKTransportError:
            reply = self._request(request)
        if not isinstance(reply, QuestionsAsked):
            raise HostSDKError("Node host SDK returned another response")
        return reply.ids

    def restart_self(self, request: RestartSelf) -> None:
        if not isinstance(self._request(request), RestartQueued):
            raise HostSDKError("Agent Host SDK returned another response")

    def close_question(self, question_id: int) -> None:
        reply = self._request(CloseUserQuestion(id=question_id))
        if not isinstance(reply, QuestionClosed):
            raise HostSDKError("Node host SDK returned another response")

    def set_steps(
        self,
        items: Sequence[StepItemIn],
        goal: str | None = None,
        *,
        operation_key: str | None = None,
    ) -> AgentStepsSnapshot:
        request = SetSteps(goal=goal, steps=list(items), operation_key=operation_key)
        try:
            reply = self._request(request)
        except HostSDKTransportError:
            reply = self._request(request)
        if not isinstance(reply, StepsUpdatedResult):
            raise HostSDKError("Node host SDK returned another response")
        return reply.snapshot

    def send_from_schedule(self, target: int | UUID, content: str, *, operation_key: str) -> None:
        # The resend after a lost reply carries the same key, so it delivers once.
        request = SendFromSchedule(target=target, content=content, operation_key=operation_key)
        try:
            reply = self._request(request)
        except HostSDKTransportError:
            reply = self._request(request)
        if not isinstance(reply, SendDelivered):
            raise HostSDKError("Node host SDK returned another response")

    def read_agents(self, request: ReadAgentDirectory) -> AgentDirectoryRead:
        response = self._request(request)
        if not isinstance(response, AgentDirectoryRead):
            raise HostSDKError("Node host SDK returned another response")
        return response

    def agent_status(self, target: UUID | int) -> AgentStatusRow:
        response = self._request(ReadAgentStatus(target=target))
        if not isinstance(response, AgentStatusRead) or response.agent is None:
            raise HostSDKError("Node host SDK returned no agent status")
        return AgentStatusRow(
            uuid=response.agent.uuid,
            alias=response.agent.alias,
            label=response.agent.label,
            status=response.status,
            working=response.working,
            active=response.active,
            liveness=response.liveness,
            last_seen_at=response.last_seen_at,
            unavailable_hosts=response.unavailable_hosts,
        )

    def agent_last_message(self, target: UUID | int) -> AgentMessageRow:
        response = self._request(ReadAgentLastMessage(target=target))
        if not isinstance(response, AgentLastMessageRead) or response.agent is None:
            raise HostSDKError("Node host SDK returned no agent message")
        return AgentMessageRow(
            uuid=response.agent.uuid,
            alias=response.agent.alias,
            label=response.agent.label,
            text=response.text,
        )

    def interrupt(
        self, target: UUID | int, message: str, *, operation_key: str | None = None
    ) -> bool:
        response = self._request(
            InterruptAgent(target=target, message=message, operation_key=operation_key)
        )
        if not isinstance(response, AgentInterruptResult):
            raise HostSDKError("Node host SDK returned another response")
        return response.interrupted

    def read_schedules(self) -> tuple[Schedule, ...]:
        response = self._request(ReadScheduleDirectory())
        if not isinstance(response, ScheduleDirectoryRead):
            raise HostSDKError("Node host SDK returned another response")
        return response.rows

    def read_schedule(self, schedule_id: int) -> Schedule:
        response = self._request(ReadScheduleDetails(schedule_id=schedule_id))
        if not isinstance(response, ScheduleDirectoryRead) or len(response.rows) != 1:
            raise HostSDKError("Node host SDK returned another response")
        return response.rows[0]

    def create_schedule(self, request: CreateSchedule) -> Schedule:
        response = self._request(request)
        if not isinstance(response, ScheduleWritten):
            raise HostSDKError("Node host SDK returned another response")
        return response.row

    def manage_schedule(self, schedule_id: int, operation: ScheduleOperation) -> Schedule:
        response = self._request(ManageSchedule(schedule_id=schedule_id, operation=operation))
        if not isinstance(response, ScheduleWritten):
            raise HostSDKError("Node host SDK returned another response")
        return response.row

    def search_memory(self, request: SearchMemory) -> tuple[MemoryHit, ...]:
        response = self._request(request)
        if not isinstance(response, MemorySearchRead):
            raise HostSDKError("Node host SDK returned another response")
        return response.hits

    def allocate_shell(
        self,
        *,
        cwd: str,
        ttl_seconds: float,
        label: str | None = None,
        is_background: bool = False,
        notify_policy: ShellNotifyPolicy | None = None,
        log_path: str | None = None,
    ) -> ShellSessionAllocated:
        response = self._request(
            AllocateShellSession(
                label=label,
                cwd=cwd,
                ttl_seconds=ttl_seconds,
                is_background=is_background,
                notify_policy=notify_policy,
                log_path=log_path,
            )
        )
        if not isinstance(response, ShellSessionAllocated):
            raise HostSDKError("Node host SDK returned another response")
        return response

    def renew_shell(self, session_id: int, ttl_seconds: float) -> ShellSessionRenewed:
        response = self._request(RenewShellSession(session_id=session_id, ttl_seconds=ttl_seconds))
        if not isinstance(response, ShellSessionRenewed):
            raise HostSDKError("Node host SDK returned another response")
        return response

    def release_shell(self, session_id: int) -> None:
        response = self._request(ReleaseShellSession(session_id=session_id))
        if not isinstance(response, ShellSessionReleased):
            raise HostSDKError("Node host SDK returned another response")

    def list_shells(self) -> ShellSessionsListed:
        response = self._request(ListShellSessions())
        if not isinstance(response, ShellSessionsListed):
            raise HostSDKError("Node host SDK returned another response")
        return response

    def complete_background_shell(
        self,
        session_id: int,
        exit_code: int,
        *,
        agent: UUID | None = None,
        completion_token: str | None = None,
    ) -> bool:
        response = self._request(
            CompleteBackgroundShell(
                agent=agent,
                session_id=session_id,
                exit_code=exit_code,
                completion_token=completion_token,
            )
        )
        if not isinstance(response, BackgroundShellCompleted):
            raise HostSDKError("Node host SDK returned another response")
        return response.delivered

    def record_model_call(self, call: CallUsage) -> None:
        # The Host books a call id once, so the resend after a lost reply cannot book it twice.
        request = RecordModelCall(call=call)
        try:
            reply = self._request(request)
        except HostSDKTransportError:
            reply = self._request(request)
        if not isinstance(reply, ModelCallRecorded):
            raise HostSDKError("Node host SDK returned another response")

    def _request(self, request: HostSDKRequest) -> HostSDKResult:
        raw = request.model_dump_json().encode() + b"\n"
        if len(raw) > HOST_SDK_FRAME_LIMIT:
            raise HostSDKError("Node host SDK request is too large")
        timeout = request.sdk_timeout()
        limit = request.sdk_read_limit()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                channel.settimeout(timeout)
                channel.connect(str(self.path))
                channel.sendall(raw)
                with channel.makefile("rb") as response:
                    line = response.readline(limit + 1)
        except OSError as exc:
            raise HostSDKTransportError("Node host SDK is unavailable") from exc
        if len(line) > limit or not line.endswith(b"\n"):
            raise HostSDKTransportError("Node host SDK response is incomplete")
        try:
            reply = HOST_SDK_RESPONSE.validate_json(line)
        except ValidationError as exc:
            raise HostSDKError("Node host SDK response is invalid") from exc
        if isinstance(reply, HostSDKRefusal):
            if reply.detail is not None:
                raise HostSDKError(reply.detail)
            self._raise_refusal(request, reply.reason)
        return reply

    @staticmethod
    def _raise_refusal(request: HostSDKRequest, reason: str) -> NoReturn:
        if isinstance(request, (ManageSchedule, ReadScheduleDetails)) and (
            reason == "schedule_not_found"
        ):
            raise LookupError(f"schedule {request.schedule_id} does not exist")
        if isinstance(request, CreateSchedule) and reason == "unknown_alias":
            raise LookupError(f"agent {request.target} is not known to this host")
        if isinstance(request, SendFromSchedule) and reason == "unknown_alias":
            raise LookupError(f"agent {request.target} is not known to this host")
        if isinstance(request, CloseUserQuestion):
            if reason == "question_not_found":
                raise LookupError(f"question {request.id} does not exist")
            if reason == "operation_conflict":
                raise ValueError(f"question {request.id} is no longer open")
        if isinstance(request, RenewShellSession):
            if reason == "shell_not_found":
                raise RuntimeError(
                    f"session {request.session_id} has no TTL row — "
                    "a pre-mandate session cannot be renewed"
                )
            if reason == "shell_expired":
                raise ValueError(
                    f"session {request.session_id} is already past its TTL — "
                    "expired sessions are reclaimed automatically; renew before the deadline"
                )
        raise HostSDKError(f"Node host SDK refused the operation: {reason}")


# meiva:note
# The host SDK client of a process whose launch environment names the host's SDK socket, or
# `None` for a process the host did not launch (no host capability is reachable from it).
def host_sdk_client(environ: Mapping[str, str]) -> HostSDKClient | None:
    configured = host_sdk_socket_from(environ)
    return None if configured is None else HostSDKClient(Path(configured))
