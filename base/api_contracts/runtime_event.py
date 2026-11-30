from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

MAX_SEQ = 2**63 - 1
AgentId = Annotated[int, Field(strict=True, gt=0, le=MAX_SEQ)]
Epoch = Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]
OpaqueId = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9_-]{1,128}$")]
SourceKey = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$")]


def _check_seq(value: str) -> str:
    if int(value) > MAX_SEQ:
        raise ValueError("Sequence exceeds the signed bigint range")
    return value


Seq = Annotated[
    str, Field(strict=True, pattern=r"^(0|[1-9][0-9]{0,18})$"), AfterValidator(_check_seq)
]
ConfirmedSeq = Annotated[
    str, Field(strict=True, pattern=r"^[1-9][0-9]{0,18}$"), AfterValidator(_check_seq)
]


def require_integer_version(value: object) -> int:
    if type(value) is not int:
        raise ValueError("A wire version must be an integer")
    return value


class RuntimeEventKind(StrEnum):
    INPUT = "input"
    PROMPT = "prompt"
    STANDING_NOTE = "standing_note"
    SYSTEM_RETURN = "system_return"
    REPLY = "reply"
    REASONING = "reasoning"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    ATTACHMENT = "attachment"
    TIMING_AMENDMENT = "timing_amendment"
    COMPACT = "compact"
    HARNESS_SWITCH = "harness_switch"
    INPUT_ACK = "input_ack"
    TURN_OPENED = "turn_opened"
    TURN_ENDED = "turn_ended"
    PHASE_CHANGED = "phase_changed"
    CONTEXT_MEMBERSHIP = "context_membership"
    FAULT = "fault"
    HISTORY_GAP = "history_gap"


class RuntimeProvenance(StrEnum):
    NATIVE = "native"
    PROVIDER = "provider"
    INBOUND = "inbound"
    HOST = "host"
    INHERITED = "inherited"
    UNATTRIBUTED = "unattributed"


class RuntimeBodyState(StrEnum):
    AVAILABLE = "available"
    NO_BODY = "no_body"
    OFFLINE = "offline"
    TIMEOUT = "timeout"
    BUDGET_EXHAUSTED = "budget_exhausted"
    REVISION_PENDING = "revision_pending"
    WITHDRAWN = "withdrawn"
    EXPIRED = "expired"


class RuntimeTextBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["text"] = "text"
    text: str
    created_at: str | None = None


class RuntimeAttachmentBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["attachment"] = "attachment"
    url: str
    mime: str
    caption: str | None = None
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)


class RuntimeInputAckBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["input_ack"] = "input_ack"
    inbound_id: AgentId


class RuntimePhaseBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["phase_changed"] = "phase_changed"
    phase: Literal["active_foreground", "waiting_background", "idle"]


class RuntimeMembershipBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["context_membership"] = "context_membership"
    first_seq: ConfirmedSeq
    last_seq: ConfirmedSeq

    @model_validator(mode="after")
    def check_extent(self) -> Self:
        if int(self.first_seq) > int(self.last_seq):
            raise ValueError("Context membership requires an ordered sequence interval")
        return self


class RuntimeTimingBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["timing_amendment"] = "timing_amendment"
    related_source_key: SourceKey
    duration_ms: int = Field(strict=True, ge=0, le=MAX_SEQ)


class RuntimeFaultBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["fault"] = "fault"
    code: Literal["auth", "quota", "transport", "rejected", "delivery_unknown", "execution"]


class RuntimeGapBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["history_gap"] = "history_gap"
    reason: Literal["withdrawn", "expired", "unrecoverable"]


RuntimeEventBody = Annotated[
    RuntimeTextBody
    | RuntimeAttachmentBody
    | RuntimeInputAckBody
    | RuntimePhaseBody
    | RuntimeMembershipBody
    | RuntimeTimingBody
    | RuntimeFaultBody
    | RuntimeGapBody,
    Field(discriminator="type"),
]


class RuntimeEventV2(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Annotated[Literal[2], BeforeValidator(require_integer_version)]
    agent_id: AgentId
    seq: ConfirmedSeq
    epoch: Epoch
    context_id: OpaqueId
    kind: RuntimeEventKind
    source_key: SourceKey
    turn_id: OpaqueId | None
    block_id: OpaqueId | None
    provenance: RuntimeProvenance
    body_state: RuntimeBodyState
    body: RuntimeEventBody | None = None

    @model_validator(mode="after")
    def validate_body(self) -> Self:
        if (self.body_state is RuntimeBodyState.AVAILABLE) != (self.body is not None):
            raise ValueError("Only an available event carries a body")
        if self.body is not None and self.body.type not in {"text", self.kind.value}:
            raise ValueError("The body type must match the event kind")
        if self.kind in {
            RuntimeEventKind.INPUT_ACK,
            RuntimeEventKind.PHASE_CHANGED,
            RuntimeEventKind.CONTEXT_MEMBERSHIP,
            RuntimeEventKind.TIMING_AMENDMENT,
            RuntimeEventKind.FAULT,
            RuntimeEventKind.HISTORY_GAP,
        } and (self.body is None or self.body.type != self.kind.value):
            raise ValueError("This event kind requires a structured body")
        return self
