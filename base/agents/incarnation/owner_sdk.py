import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias

OWNER_SDK_FRAME_LIMIT = 64 * 1024


class OwnerSDKError(RuntimeError): ...


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class IdentifyCaller(_Wire):
    action: Literal["identity"] = "identity"


class SendToAgent(_Wire):
    action: Literal["send"] = "send"
    target: UUID7 | LegacyAgentAlias
    operation_key: str
    content: str


class CallerIdentity(_Wire):
    result: Literal["identity"] = "identity"
    agent: UUID7
    workspace: Path
    alias: LegacyAgentAlias | None = None


class SendAccepted(_Wire):
    result: Literal["accepted"] = "accepted"


class OwnerSDKRefusal(_Wire):
    result: Literal["refused"] = "refused"
    reason: Literal[
        "unauthorized", "invalid_request", "operation_conflict", "unavailable", "unknown_alias"
    ]


OWNER_SDK_REQUEST: TypeAdapter[IdentifyCaller | SendToAgent] = TypeAdapter(
    Annotated[IdentifyCaller | SendToAgent, Field(discriminator="action")]
)
OWNER_SDK_RESPONSE: TypeAdapter[CallerIdentity | SendAccepted | OwnerSDKRefusal] = TypeAdapter(
    Annotated[CallerIdentity | SendAccepted | OwnerSDKRefusal, Field(discriminator="result")]
)


@dataclass(frozen=True, slots=True)
class OwnerSDKClient:
    path: Path

    def identity(self) -> CallerIdentity:
        reply = self._request(IdentifyCaller())
        if not isinstance(reply, CallerIdentity):
            raise OwnerSDKError("Node owner SDK returned another response")
        return reply

    def send(self, target: UUID | int, content: str, *, operation_key: str) -> None:
        reply = self._request(
            SendToAgent(target=target, operation_key=operation_key, content=content)
        )
        if not isinstance(reply, SendAccepted):
            raise OwnerSDKError("Node owner SDK returned another response")

    def _request(self, request: IdentifyCaller | SendToAgent) -> CallerIdentity | SendAccepted:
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
            raise OwnerSDKError("Node owner SDK is unavailable") from exc
        if len(line) > OWNER_SDK_FRAME_LIMIT or not line.endswith(b"\n"):
            raise OwnerSDKError("Node owner SDK response is incomplete")
        try:
            reply = OWNER_SDK_RESPONSE.validate_json(line)
        except ValidationError as exc:
            raise OwnerSDKError("Node owner SDK response is invalid") from exc
        if isinstance(reply, OwnerSDKRefusal):
            raise OwnerSDKError(f"Node owner SDK refused the operation: {reply.reason}")
        return reply
