import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, ClassVar, Literal, NoReturn
from uuid import UUID

from pydantic import (
    UUID7,
    AfterValidator,
    AwareDatetime,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_liveness import AgentLivenessState
from base.api_contracts.conversation.ask import AskBatch
from base.api_contracts.conversation.inbox_delivery import InboxDelivery, StrictInboxDelivery
from base.api_contracts.conversation.timeline_v4 import (
    DEFAULT_TIMELINE_PAGE_LIMIT,
    MAX_TIMELINE_PAGE_LIMIT,
    TimelinePageV4,
)
from base.api_contracts.conversation.user_delivery import (
    MAX_AGENT_STEPS,
    AgentStepsSnapshot,
    StepGoal,
    StepItemIn,
    reject_goal_when_clearing,
    validate_steps_goal,
)
from base.api_contracts.harness.arp.jsonl import CallUsage
from base.api_contracts.harness.values import AgentRunStatus
from base.api_contracts.host.agent_roster import (
    DEFAULT_DIRECTORY_LIMIT,
    AgentDirectoryPage,
    AgentDirectoryRow,
    DirectoryCursor,
    DirectoryLimit,
    DirectorySearch,
)
from base.api_contracts.host.host_capability_wire import (
    HOST_SDK_FRAME_LIMIT,
    HOST_SDK_READ_LIMIT,
    MAX_RESTART_LETTER_BYTES,
    SDK_CATALOGUE_TIMEOUT_SECONDS,
    SDK_SLOW_TIMEOUT_SECONDS,
    AliasClaimed,
    ClaimAlias,
    CreateSchedule,
    HostCapabilityCall,
    HostCapabilityResult,
    ManageSchedule,
    MemoryHit,
    MemorySearchRead,
    ScheduleId,
    ScheduleWritten,
    SdkWire,
    SearchMemory,
    SendFromSchedule,
)
from base.api_contracts.host.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    SpawnLabel,
    SpawnModel,
    SpawnPrompt,
)
from base.api_contracts.host.schedule_capability import Schedule, ScheduleOperation
from base.api_contracts.runtime_event import AgentAlias, ConfirmedSeq, Seq, UnavailableHosts
from base.host.env.agent_env import host_sdk_socket_from


class HostSDKError(RuntimeError): ...


class _HostSDKTransportError(HostSDKError): ...


class _Wire(SdkWire):
    pass


class IdentifyCaller(_Wire):
    action: Literal["identity"] = "identity"


class SelfRestartOverlay(_Wire):
    harness: Harness
    llm_model: Annotated[str, Field(pattern=r"\S", max_length=256)]
    reasoning_effort: str | None = None


def _restart_letter(value: str) -> str:
    if len(value.encode("utf-8")) > MAX_RESTART_LETTER_BYTES:
        raise ValueError("A restart letter is at most 64 KiB of UTF-8")
    return value


type RestartLetter = Annotated[str, AfterValidator(_restart_letter)]


class RestartSelf(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_CATALOGUE_TIMEOUT_SECONDS
    action: Literal["self_restart"] = "self_restart"
    message: RestartLetter
    config_overlay: SelfRestartOverlay


class RestartQueued(_Wire):
    result: Literal["restart_queued"] = "restart_queued"


class ReadSelfTimeline(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["self_timeline"] = "self_timeline"
    before_seq: ConfirmedSeq | None = None
    after_seq: Seq | None = None
    limit: Annotated[int, Field(ge=1, le=MAX_TIMELINE_PAGE_LIMIT)] = DEFAULT_TIMELINE_PAGE_LIMIT


class SelfTimelineRead(_Wire):
    result: Literal["self_timeline_read"] = "self_timeline_read"
    page: TimelinePageV4


class SpawnAgent(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_CATALOGUE_TIMEOUT_SECONDS
    action: Literal["spawn"] = "spawn"
    prompt: SpawnPrompt | None = None
    label: SpawnLabel
    harness: Harness | None = None
    model: SpawnModel
    reasoning_effort: str | None = None
    machine: str | None = None
    display_to_user: bool = False


class SpawnAccepted(_Wire):
    result: Literal["spawned"] = "spawned"
    agent: UUID7
    alias: AgentAlias | None


class SendToAgent(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    action: Literal["send"] = "send"
    target: UUID7 | AgentAlias
    operation_key: str
    content: str
    delivery: StrictInboxDelivery | None = None


class AskUser(_Wire):
    action: Literal["ask_user"] = "ask_user"
    operation_key: Annotated[str, Field(min_length=1, max_length=256)]
    body: AskBatch


class DisplayToUser(_Wire):
    action: Literal["display_to_user"] = "display_to_user"
    operation_key: Annotated[str, Field(min_length=1, max_length=256)]
    content: Annotated[str, Field(min_length=1)]


class DisplayedToUser(_Wire):
    result: Literal["displayed_to_user"] = "displayed_to_user"


class CloseUserQuestion(_Wire):
    action: Literal["close_user_question"] = "close_user_question"
    id: Annotated[int, Field(gt=0, le=2**53 - 1)]


class QuestionsAsked(_Wire):
    result: Literal["questions_asked"] = "questions_asked"
    ids: list[int]


class QuestionClosed(_Wire):
    result: Literal["question_closed"] = "question_closed"


class SetSteps(_Wire):
    action: Literal["set_steps"] = "set_steps"
    operation_key: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    goal: StepGoal | None = None
    steps: list[StepItemIn] = Field(max_length=MAX_AGENT_STEPS)

    @model_validator(mode="before")
    @classmethod
    def _clearing_goal(cls, data: object) -> object:
        return reject_goal_when_clearing(data)

    @model_validator(mode="after")
    def _goal_matches_steps(self) -> "SetSteps":
        validate_steps_goal(self.goal, has_steps=bool(self.steps))
        return self


class StepsUpdatedResult(_Wire):
    result: Literal["steps_updated"] = "steps_updated"
    snapshot: AgentStepsSnapshot


type ShellNotifyPolicy = Literal["always", "on_failure", "never"]
type ShellSessionId = Annotated[int, Field(ge=0, le=2**53 - 1)]


class AllocateShellSession(_Wire):
    action: Literal["shell_allocate"] = "shell_allocate"
    label: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    cwd: Annotated[str, Field(min_length=1, max_length=4096)]
    ttl_seconds: Annotated[float, Field(gt=0, le=259_200)]
    is_background: bool = False
    notify_policy: ShellNotifyPolicy | None = None
    log_path: Annotated[str, Field(min_length=1, max_length=4096)] | None = None


class RenewShellSession(_Wire):
    action: Literal["shell_renew"] = "shell_renew"
    session_id: ShellSessionId
    ttl_seconds: Annotated[float, Field(gt=0, le=259_200)]


class ReleaseShellSession(_Wire):
    action: Literal["shell_release"] = "shell_release"
    session_id: ShellSessionId


class ListShellSessions(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["shell_list"] = "shell_list"


class CompleteBackgroundShell(_Wire):
    action: Literal["shell_complete_background"] = "shell_complete_background"
    agent: UUID7 | None = None
    session_id: ShellSessionId
    exit_code: Annotated[int, Field(ge=0, le=255)]
    completion_token: Annotated[str, Field(min_length=1, max_length=256)] | None = None


class ShellSessionRow(_Wire):
    session_id: int
    pty_name: str
    label: str | None
    cwd: str
    created_at: AwareDatetime
    expires_at: AwareDatetime
    is_background: bool
    notify_policy: ShellNotifyPolicy | None = None
    log_path: str | None = None


class ShellSessionAllocated(_Wire):
    result: Literal["shell_allocated"] = "shell_allocated"
    session_id: int
    pty_name: str
    pty_socket: Path
    expires_at: AwareDatetime
    completion_token: str | None = None
    log_path: str | None = None


class ShellSessionRenewed(_Wire):
    result: Literal["shell_renewed"] = "shell_renewed"
    previous_expires_at: AwareDatetime
    expires_at: AwareDatetime


class ShellSessionReleased(_Wire):
    result: Literal["shell_released"] = "shell_released"


class ShellSessionsListed(_Wire):
    result: Literal["shell_listed"] = "shell_listed"
    sessions: tuple[ShellSessionRow, ...]
    pty_socket: Path


class BackgroundShellCompleted(_Wire):
    result: Literal["shell_background_completed"] = "shell_background_completed"
    delivered: bool


class RecordModelCall(_Wire):
    action: Literal["record_model_call"] = "record_model_call"
    call: CallUsage


class ModelCallRecorded(_Wire):
    result: Literal["model_call_recorded"] = "model_call_recorded"


class ReadAgentDirectory(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["read_agents"] = "read_agents"
    display_to_user: bool | None = None
    query: DirectorySearch = ""
    cursor: DirectoryCursor | None = None
    limit: DirectoryLimit = DEFAULT_DIRECTORY_LIMIT


class ReadAgentStatus(_Wire):
    action: Literal["agent_status"] = "agent_status"
    target: UUID7 | AgentAlias


class ReadAgentLastMessage(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["agent_last_message"] = "agent_last_message"
    target: UUID7 | AgentAlias


class InterruptAgent(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    action: Literal["agent_interrupt"] = "agent_interrupt"
    target: UUID7 | AgentAlias
    message: Annotated[str, Field(min_length=1, pattern=r"\S")]
    operation_key: Annotated[str, Field(min_length=1, max_length=256)] | None = None


type HostAgentCall = ReadAgentStatus | ReadAgentLastMessage | InterruptAgent


def _missing(value: object) -> bool:
    return value is None


def _complete(hosts: tuple[str, ...]) -> bool:
    return not hosts


class AgentStatusRead(_Wire):
    result: Literal["agent_status"] = "agent_status"
    status: AgentRunStatus
    agent: AgentDirectoryRow | None = Field(default=None, exclude_if=_missing)
    working: bool | None = Field(default=None, exclude_if=_missing)
    active: bool | None = Field(default=None, exclude_if=_missing)
    liveness: AgentLivenessState | None = Field(default=None, exclude_if=_missing)
    last_seen_at: AwareDatetime | None = Field(default=None, exclude_if=_missing)
    unavailable_hosts: UnavailableHosts = Field(default=(), exclude_if=_complete)


class AgentLastMessageRead(_Wire):
    result: Literal["agent_last_message"] = "agent_last_message"
    text: str | None
    agent: AgentDirectoryRow | None = Field(default=None, exclude_if=_missing)


class AgentInterruptResult(_Wire):
    result: Literal["agent_interrupt"] = "agent_interrupt"
    interrupted: bool


type HostAgentResult = AgentStatusRead | AgentLastMessageRead | AgentInterruptResult


class ReadScheduleDirectory(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["read_schedules"] = "read_schedules"


class ReadScheduleDetails(_Wire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["read_schedule"] = "read_schedule"
    schedule_id: ScheduleId


type HostSDKRead = ReadAgentDirectory | ReadScheduleDirectory | ReadScheduleDetails


class AgentDirectoryRead(AgentDirectoryPage[int | None]):
    result: Literal["agent_directory"] = "agent_directory"
    total: int | None = Field(default=None, exclude_if=_missing)


class ScheduleDirectoryRead(_Wire):
    result: Literal["schedule_directory"] = "schedule_directory"
    rows: tuple[Schedule, ...]


class CallerIdentity(_Wire):
    result: Literal["identity"] = "identity"
    agent: UUID7
    workspace: Path
    alias: AgentAlias | None = None


class SendDelivered(_Wire):
    """The target's inbox holds the message."""

    result: Literal["delivered"] = "delivered"


class HostSDKRefusal(_Wire):
    result: Literal["refused"] = "refused"
    reason: Literal[
        "unauthorized",
        "invalid_request",
        "operation_conflict",
        "unavailable",
        "unknown_alias",
        "cluster_unavailable",
        "alias_unavailable",
        "schedule_not_found",
        "question_not_found",
        "shell_not_found",
        "shell_expired",
        "not_delivered",
    ]
    detail: str | None = Field(default=None, exclude_if=_missing)


type HostSDKRequest = (
    IdentifyCaller
    | SendToAgent
    | HostSDKRead
    | SpawnAgent
    | RestartSelf
    | ReadSelfTimeline
    | HostAgentCall
    | AskUser
    | DisplayToUser
    | CloseUserQuestion
    | SetSteps
    | AllocateShellSession
    | RenewShellSession
    | ReleaseShellSession
    | ListShellSessions
    | CompleteBackgroundShell
    | RecordModelCall
    | HostCapabilityCall
)
type HostSDKResult = (
    CallerIdentity
    | SendDelivered
    | AgentDirectoryRead
    | ScheduleDirectoryRead
    | SpawnAccepted
    | RestartQueued
    | SelfTimelineRead
    | HostAgentResult
    | QuestionsAsked
    | DisplayedToUser
    | QuestionClosed
    | StepsUpdatedResult
    | ShellSessionAllocated
    | ShellSessionRenewed
    | ShellSessionReleased
    | ShellSessionsListed
    | BackgroundShellCompleted
    | ModelCallRecorded
    | HostCapabilityResult
)

HOST_SDK_REQUEST: TypeAdapter[HostSDKRequest] = TypeAdapter(
    Annotated[HostSDKRequest, Field(discriminator="action")]
)
HOST_SDK_RESPONSE: TypeAdapter[HostSDKResult | HostSDKRefusal] = TypeAdapter(
    Annotated[HostSDKResult | HostSDKRefusal, Field(discriminator="result")]
)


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
        except _HostSDKTransportError as exc:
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
        except _HostSDKTransportError:
            reply = self._request(request)
        if not isinstance(reply, QuestionsAsked):
            raise HostSDKError("Node host SDK returned another response")
        return reply.ids

    def display_to_user(self, content: str, *, operation_key: str) -> None:
        request = DisplayToUser(content=content, operation_key=operation_key)
        try:
            reply = self._request(request)
        except _HostSDKTransportError:
            reply = self._request(request)
        if not isinstance(reply, DisplayedToUser):
            raise HostSDKError("Node host SDK returned another response")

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
        except _HostSDKTransportError:
            reply = self._request(request)
        if not isinstance(reply, StepsUpdatedResult):
            raise HostSDKError("Node host SDK returned another response")
        return reply.snapshot

    def send_from_schedule(self, target: int | UUID, content: str, *, operation_key: str) -> None:
        # The resend after a lost reply carries the same key, so it delivers once.
        request = SendFromSchedule(target=target, content=content, operation_key=operation_key)
        try:
            reply = self._request(request)
        except _HostSDKTransportError:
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
        except _HostSDKTransportError:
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
            raise _HostSDKTransportError("Node host SDK is unavailable") from exc
        if len(line) > limit or not line.endswith(b"\n"):
            raise _HostSDKTransportError("Node host SDK response is incomplete")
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
