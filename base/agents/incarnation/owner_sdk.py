import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias

OWNER_SDK_FRAME_LIMIT = 64 * 1024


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


class SendToAgent(_Wire):
    action: Literal["send"] = "send"
    target: UUID7 | LegacyAgentAlias
    operation_key: str
    content: str


type ScheduleCallOrdinal = Annotated[int, Field(gt=0, le=2**63 - 1)]


class ReserveScheduleCall(_Wire):
    action: Literal["schedule_reserve"] = "schedule_reserve"
    target: LegacyAgentAlias


class SendFromSchedule(_Wire):
    action: Literal["schedule_send"] = "schedule_send"
    target: LegacyAgentAlias
    ordinal: ScheduleCallOrdinal
    content: str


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
        "unauthorized", "invalid_request", "operation_conflict", "unavailable", "unknown_alias"
    ]


type OwnerSDKRequest = (
    IdentifyCaller | SendToAgent | ReserveScheduleCall | SendFromSchedule | ReadWorkspace
)
type OwnerSDKResult = CallerIdentity | SendAccepted | ReservedScheduleCall | WorkspaceRead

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

    def send(self, target: UUID | int, content: str, *, operation_key: str) -> None:
        reply = self._request(
            SendToAgent(target=target, operation_key=operation_key, content=content)
        )
        if not isinstance(reply, SendAccepted):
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

    def _schedule_request(self, request: ReserveScheduleCall | SendFromSchedule) -> OwnerSDKResult:
        try:
            return self._request(request)
        except _OwnerSDKTransportError:
            return self._request(request)

    def _request(self, request: OwnerSDKRequest) -> OwnerSDKResult:
        raw = request.model_dump_json().encode() + b"\n"
        if len(raw) > OWNER_SDK_FRAME_LIMIT:
            raise OwnerSDKError("Node owner SDK request is too large")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                channel.settimeout(6)
                channel.connect(str(self.path))
                channel.sendall(raw)
                with channel.makefile("rb") as response:
                    line = response.readline(OWNER_SDK_FRAME_LIMIT + 1)
        except OSError as exc:
            raise _OwnerSDKTransportError("Node owner SDK is unavailable") from exc
        if len(line) > OWNER_SDK_FRAME_LIMIT or not line.endswith(b"\n"):
            raise _OwnerSDKTransportError("Node owner SDK response is incomplete")
        try:
            reply = OWNER_SDK_RESPONSE.validate_json(line)
        except ValidationError as exc:
            raise OwnerSDKError("Node owner SDK response is invalid") from exc
        if isinstance(reply, OwnerSDKRefusal):
            raise OwnerSDKError(f"Node owner SDK refused the operation: {reply.reason}")
        return reply
