import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    UUID7,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)

from base.api_contracts.agent_contract import Harness
from base.api_contracts.ask import AskBatch
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias

OWNER_SDK_FRAME_LIMIT = 64 * 1024
OWNER_SDK_READ_LIMIT = 4 * 1024 * 1024


class OwnerSDKError(RuntimeError): ...


class _OwnerSDKTransportError(OwnerSDKError): ...


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class IdentifyCaller(_Wire):
    action: Literal["identity"] = "identity"


type WorkspaceReadName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]


class ReadWorkspace(_Wire):
    action: Literal["workspace_read"] = "workspace_read"
    tool: WorkspaceReadName
    session: UUID


class SpawnAgent(_Wire):
    action: Literal["spawn"] = "spawn"
    operation_key: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    prompt: Annotated[str, Field(min_length=1, max_length=16_384)] | None = None
    label: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    harness: Harness | None = None
    model: Annotated[str, Field(min_length=1)] | None = None
    reasoning_effort: str | None = None
    machine: str | None = None
    display_to_user: bool = False


class SpawnAccepted(_Wire):
    result: Literal["spawned"] = "spawned"
    alias: LegacyAgentAlias


class SendToAgent(_Wire):
    action: Literal["send"] = "send"
    target: UUID7 | LegacyAgentAlias
    operation_key: str
    content: str


class AskUser(_Wire):
    action: Literal["ask_user"] = "ask_user"
    operation_key: Annotated[str, Field(min_length=1, max_length=256)]
    body: AskBatch


class CloseUserQuestion(_Wire):
    action: Literal["close_user_question"] = "close_user_question"
    id: Annotated[int, Field(gt=0, le=2**53 - 1)]


class QuestionsAsked(_Wire):
    result: Literal["questions_asked"] = "questions_asked"
    ids: list[int]


class QuestionClosed(_Wire):
    result: Literal["question_closed"] = "question_closed"


type ScheduleCallOrdinal = Annotated[int, Field(gt=0, le=2**63 - 1)]


class ReserveScheduleCall(_Wire):
    action: Literal["schedule_reserve"] = "schedule_reserve"
    target: LegacyAgentAlias


class SendFromSchedule(_Wire):
    action: Literal["schedule_send"] = "schedule_send"
    target: LegacyAgentAlias
    ordinal: ScheduleCallOrdinal
    content: str


class ReadAgentDirectory(_Wire):
    action: Literal["read_agents"] = "read_agents"
    display_to_user: bool | None = None
    query: Annotated[str, Field(max_length=200)] = ""
    before_id: LegacyAgentAlias | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 100


class ReadAgentStatus(_Wire):
    action: Literal["agent_status"] = "agent_status"
    target: LegacyAgentAlias


class ReadAgentLastMessage(_Wire):
    action: Literal["agent_last_message"] = "agent_last_message"
    target: LegacyAgentAlias


class InterruptAgent(_Wire):
    action: Literal["agent_interrupt"] = "agent_interrupt"
    target: LegacyAgentAlias
    message: Annotated[str, Field(min_length=1, pattern=r"\S")]
    operation_key: Annotated[str, Field(min_length=1, max_length=256)] | None = None


type OwnerAgentCall = ReadAgentStatus | ReadAgentLastMessage | InterruptAgent


class AgentStatusRead(_Wire):
    result: Literal["agent_status"] = "agent_status"
    status: Literal["running", "idling"]


class AgentLastMessageRead(_Wire):
    result: Literal["agent_last_message"] = "agent_last_message"
    text: str | None


class AgentInterruptResult(_Wire):
    result: Literal["agent_interrupt"] = "agent_interrupt"
    interrupted: bool


type OwnerAgentResult = AgentStatusRead | AgentLastMessageRead | AgentInterruptResult


class ReadScheduleDirectory(_Wire):
    action: Literal["read_schedules"] = "read_schedules"


class ReadScheduleDetails(_Wire):
    action: Literal["read_schedule"] = "read_schedule"
    schedule_id: ScheduleCallOrdinal


type OwnerSDKRead = ReadAgentDirectory | ReadScheduleDirectory | ReadScheduleDetails


class AgentDirectoryRow(_Wire):
    agent_id: LegacyAgentAlias
    label: str | None
    status: Literal["running", "idling"]
    spawner: str
    machine: str
    last_active_at: AwareDatetime
    display_to_user: bool
    original_machine: Annotated[str, Field(min_length=1)] | None = None


def _complete_scope(value: object) -> bool:
    return value == "complete"


def _no_uncovered_legacy(value: object) -> bool:
    return value == 0


class AgentDirectoryRead(_Wire):
    result: Literal["agent_directory"] = "agent_directory"
    agents: tuple[AgentDirectoryRow, ...]
    next_cursor: LegacyAgentAlias | None
    scope: Literal["complete", "configured"] = Field(default="complete", exclude_if=_complete_scope)
    uncovered_legacy_count: int = Field(default=0, ge=0, exclude_if=_no_uncovered_legacy)


type ScheduleReadFields = dict[str, int | str | bool | None]


class ScheduleDirectoryRead(_Wire):
    result: Literal["schedule_directory"] = "schedule_directory"
    rows: tuple[ScheduleReadFields, ...]


class CallerIdentity(_Wire):
    result: Literal["identity"] = "identity"
    agent: UUID7
    workspace: Path
    alias: LegacyAgentAlias | None = None


class SendAccepted(_Wire):
    result: Literal["accepted"] = "accepted"


class WorkspaceRead(_Wire):
    result: Literal["workspace_read"] = "workspace_read"
    content: str


class ReservedScheduleCall(_Wire):
    result: Literal["schedule_reserved"] = "schedule_reserved"
    ordinal: ScheduleCallOrdinal


class OwnerSDKRefusal(_Wire):
    result: Literal["refused"] = "refused"
    reason: Literal[
        "unauthorized",
        "invalid_request",
        "operation_conflict",
        "unavailable",
        "unknown_alias",
        "cluster_unavailable",
        "schedule_not_found",
        "question_not_found",
    ]


type OwnerSDKRequest = (
    IdentifyCaller
    | SendToAgent
    | ReserveScheduleCall
    | SendFromSchedule
    | OwnerSDKRead
    | ReadWorkspace
    | SpawnAgent
    | OwnerAgentCall
    | AskUser
    | CloseUserQuestion
)
type OwnerSDKResult = (
    CallerIdentity
    | SendAccepted
    | ReservedScheduleCall
    | AgentDirectoryRead
    | ScheduleDirectoryRead
    | WorkspaceRead
    | SpawnAccepted
    | OwnerAgentResult
    | QuestionsAsked
    | QuestionClosed
)

OWNER_SDK_REQUEST: TypeAdapter[OwnerSDKRequest] = TypeAdapter(
    Annotated[OwnerSDKRequest, Field(discriminator="action")]
)
OWNER_SDK_RESPONSE: TypeAdapter[OwnerSDKResult | OwnerSDKRefusal] = TypeAdapter(
    Annotated[OwnerSDKResult | OwnerSDKRefusal, Field(discriminator="result")]
)


@dataclass(frozen=True, slots=True)
class OwnerSDKClient:
    path: Path

    def identity(self) -> CallerIdentity:
        reply = self._request(IdentifyCaller())
        if not isinstance(reply, CallerIdentity):
            raise OwnerSDKError("Node owner SDK returned another response")
        return reply

    def read_workspace(self, tool: str, session: UUID) -> str:
        reply = self._request(ReadWorkspace(tool=tool, session=session))
        if not isinstance(reply, WorkspaceRead):
            raise OwnerSDKError("Node owner SDK returned another response")
        return reply.content

    def spawn(self, request: SpawnAgent) -> int:
        reply = self._request(request)
        if not isinstance(reply, SpawnAccepted):
            raise OwnerSDKError("Node owner SDK returned another response")
        return reply.alias

    def send(self, target: UUID | int, content: str, *, operation_key: str) -> None:
        reply = self._request(
            SendToAgent(target=target, operation_key=operation_key, content=content)
        )
        if not isinstance(reply, SendAccepted):
            raise OwnerSDKError("Node owner SDK returned another response")

    def ask(self, body: AskBatch, *, operation_key: str) -> list[int]:
        request = AskUser(body=body, operation_key=operation_key)
        try:
            reply = self._request(request)
        except _OwnerSDKTransportError:
            reply = self._request(request)
        if not isinstance(reply, QuestionsAsked):
            raise OwnerSDKError("Node owner SDK returned another response")
        return reply.ids

    def close_question(self, question_id: int) -> None:
        reply = self._request(CloseUserQuestion(id=question_id))
        if not isinstance(reply, QuestionClosed):
            raise OwnerSDKError("Node owner SDK returned another response")

    def reserve_schedule_call(self, target: int) -> int:
        reply = self._schedule_request(ReserveScheduleCall(target=target))
        if not isinstance(reply, ReservedScheduleCall):
            raise OwnerSDKError("Node owner SDK returned another response")
        return reply.ordinal

    def send_from_schedule(self, target: int, content: str, *, ordinal: int | None = None) -> None:
        if ordinal is None:
            ordinal = self.reserve_schedule_call(target)
        reply = self._schedule_request(
            SendFromSchedule(target=target, content=content, ordinal=ordinal)
        )
        if not isinstance(reply, SendAccepted):
            raise OwnerSDKError("Node owner SDK returned another response")

    def read_agents(self, request: ReadAgentDirectory) -> AgentDirectoryRead:
        response = self._request(request)
        if not isinstance(response, AgentDirectoryRead):
            raise OwnerSDKError("Node owner SDK returned another response")
        return response

    def agent_status(self, target: int) -> Literal["running", "idling"]:
        response = self._request(ReadAgentStatus(target=target))
        if not isinstance(response, AgentStatusRead):
            raise OwnerSDKError("Node owner SDK returned another response")
        return response.status

    def agent_last_message(self, target: int) -> str | None:
        response = self._request(ReadAgentLastMessage(target=target))
        if not isinstance(response, AgentLastMessageRead):
            raise OwnerSDKError("Node owner SDK returned another response")
        return response.text

    def interrupt(self, target: int, message: str, *, operation_key: str | None = None) -> bool:
        response = self._request(
            InterruptAgent(target=target, message=message, operation_key=operation_key)
        )
        if not isinstance(response, AgentInterruptResult):
            raise OwnerSDKError("Node owner SDK returned another response")
        return response.interrupted

    def read_schedules(self) -> tuple[ScheduleReadFields, ...]:
        response = self._request(ReadScheduleDirectory())
        if not isinstance(response, ScheduleDirectoryRead):
            raise OwnerSDKError("Node owner SDK returned another response")
        return response.rows

    def read_schedule(self, schedule_id: int) -> ScheduleReadFields:
        response = self._request(ReadScheduleDetails(schedule_id=schedule_id))
        if not isinstance(response, ScheduleDirectoryRead) or len(response.rows) != 1:
            raise OwnerSDKError("Node owner SDK returned another response")
        return response.rows[0]

    def _schedule_request(self, request: ReserveScheduleCall | SendFromSchedule) -> OwnerSDKResult:
        try:
            return self._request(request)
        except _OwnerSDKTransportError:
            return self._request(request)

    def _request(self, request: OwnerSDKRequest) -> OwnerSDKResult:
        raw = request.model_dump_json().encode() + b"\n"
        if len(raw) > OWNER_SDK_FRAME_LIMIT:
            raise OwnerSDKError("Node owner SDK request is too large")
        read = isinstance(
            request,
            (ReadAgentDirectory, ReadScheduleDirectory, ReadScheduleDetails, ReadAgentLastMessage),
        )
        timeout = 20 if read or isinstance(request, InterruptAgent) else 6
        limit = OWNER_SDK_READ_LIMIT if read else OWNER_SDK_FRAME_LIMIT
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                channel.settimeout(timeout)
                channel.connect(str(self.path))
                channel.sendall(raw)
                with channel.makefile("rb") as response:
                    line = response.readline(limit + 1)
        except OSError as exc:
            raise _OwnerSDKTransportError("Node owner SDK is unavailable") from exc
        if len(line) > limit or not line.endswith(b"\n"):
            raise _OwnerSDKTransportError("Node owner SDK response is incomplete")
        try:
            reply = OWNER_SDK_RESPONSE.validate_json(line)
        except ValidationError as exc:
            raise OwnerSDKError("Node owner SDK response is invalid") from exc
        if isinstance(reply, OwnerSDKRefusal):
            if isinstance(request, CloseUserQuestion):
                if reply.reason == "question_not_found":
                    raise LookupError(f"question {request.id} does not exist")
                if reply.reason == "operation_conflict":
                    raise ValueError(f"question {request.id} is no longer open")
            raise OwnerSDKError(f"Node owner SDK refused the operation: {reply.reason}")
        return reply
