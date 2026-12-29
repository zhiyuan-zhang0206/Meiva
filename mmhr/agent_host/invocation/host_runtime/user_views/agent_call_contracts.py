from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from base.api_contracts.conversation.chat.live_chat import LiveTurnID
from base.api_contracts.harness.values import AgentRunStatus
from base.api_contracts.runtime.agent.agent_liveness import AgentLivenessState
from base.api_contracts.runtime.events import MAX_SEQ, UnavailableHosts

type Token = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Snapshot(_Wire):
    action: Literal["snapshot"] = "snapshot"


class ReadStatus(_Wire):
    action: Literal["read_status"] = "read_status"


class LastMessage(_Wire):
    action: Literal["last_message"] = "last_message"


class Interrupt(_Wire):
    action: Literal["interrupt"] = "interrupt"
    turn_id: LiveTurnID | None
    operation_key: Token
    message: Annotated[str, Field(min_length=1, max_length=64 * 1024, pattern=r"\S")] | None


class TurnSnapshot(_Wire):
    kind: Literal["snapshot"] = "snapshot"
    turn_id: LiveTurnID | None


class LastMessageResult(_Wire):
    kind: Literal["last_message"] = "last_message"
    text: str | None


def _unset(value: object) -> bool:
    return value is None


def _complete(hosts: tuple[str, ...]) -> bool:
    return not hosts


class StatusResult(_Wire):
    kind: Literal["status"] = "status"
    status: AgentRunStatus
    working: bool | None = Field(default=None, exclude_if=_unset)
    active: bool | None = Field(default=None, exclude_if=_unset)
    liveness: AgentLivenessState | None = Field(default=None, exclude_if=_unset)
    last_seen_at: AwareDatetime | None = Field(default=None, exclude_if=_unset)
    unavailable_hosts: UnavailableHosts = Field(default=(), exclude_if=_complete)


class InterruptResult(_Wire):
    kind: Literal["interrupt"] = "interrupt"
    interrupted: bool
    inbox_id: Annotated[int, Field(gt=0, le=MAX_SEQ)] | None
