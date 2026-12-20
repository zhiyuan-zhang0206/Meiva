from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

MAX_SEQ = 2**63 - 1
# A numeric Agent alias is a JSON number that the browser and the app's JavaScript read as one
# IEEE-754 double, so the wire contract keeps it inside the exactly representable range.
MAX_SAFE_INTEGER = 2**53 - 1
AgentId = Annotated[int, Field(strict=True, gt=0, le=MAX_SEQ)]
type LegacyAgentAlias = Annotated[int, Field(gt=0, le=MAX_SAFE_INTEGER)]
Epoch = Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]
OpaqueId = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9_-]{1,128}$")]
SourceKey = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$")]


def _ordered_hosts(hosts: tuple[str, ...]) -> tuple[str, ...]:
    if tuple(sorted(set(hosts))) != hosts:
        raise ValueError("Unavailable hosts must be unique and sorted")
    return hosts


type UnavailableHosts = Annotated[
    tuple[Annotated[str, Field(pattern=r"\S")], ...],
    AfterValidator(_ordered_hosts),
]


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


def truncate_utc_ms(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Runtime event timestamp must be timezone-aware")
    utc = value.astimezone(UTC)
    return utc.replace(microsecond=(utc.microsecond // 1000) * 1000)


def format_utc_ms(value: datetime) -> str:
    return truncate_utc_ms(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _check_timestamp(value: str) -> str:
    _ = datetime.fromisoformat(value)
    return value


Timestamp = Annotated[
    str,
    Field(strict=True, pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$"),
    AfterValidator(_check_timestamp),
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
    CONTEXT_MEMBERSHIP = "context_membership"
    FAULT = "fault"
    HISTORY_GAP = "history_gap"


class RuntimeProvenance(StrEnum):
    MEIVA = "meiva"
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


def _omitted_when_none(value: object) -> bool:
    return value is None


class ImageDimensions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    width: int = Field(gt=0)
    height: int = Field(gt=0)


class TimelineUploadFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    size: int = Field(ge=0)
    content_type: str = Field(min_length=1)
    url: str = Field(min_length=1)
    width: int | None = Field(default=None, gt=0, exclude_if=_omitted_when_none)
    height: int | None = Field(default=None, gt=0, exclude_if=_omitted_when_none)


class Quote(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    source_agent_id: int = Field(gt=0)
    source_item_id: str = Field(min_length=1, max_length=512)
    source_message_id: str | None = Field(default=None, max_length=512)
    source_inbound_id: int | None = Field(default=None, gt=0)
    source_block_idx: int | None = Field(default=None, ge=0)
    author: str = Field(min_length=1, max_length=128)
    created_at: str | None = Field(default=None, max_length=64)
    text: str = Field(min_length=1, max_length=4000)
    source_seq: ConfirmedSeq | None = Field(default=None, exclude_if=_omitted_when_none)

    @field_validator("text")
    @classmethod
    def nonempty_selection(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("quote requires a nonempty text selection")
        return value


class SdkCall(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str
    count: int


class RuntimeTextBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["text"] = "text"
    text: str
    created_at: str | None = Field(default=None, exclude_if=_omitted_when_none)
    source: str | None = Field(default=None, exclude_if=_omitted_when_none)
    show_timestamp: bool = True


class RuntimeInputBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["input"] = "input"
    text: str
    created_at: str | None = Field(default=None, exclude_if=_omitted_when_none)
    source: str | None = Field(default=None, exclude_if=_omitted_when_none)
    inbound_id: int | None = Field(default=None, exclude_if=_omitted_when_none)
    browser_send_id: str | None = Field(default=None, exclude_if=_omitted_when_none)
    quote: Quote | None = Field(default=None, exclude_if=_omitted_when_none)
    images: list[str] | None = Field(default=None, exclude_if=_omitted_when_none)
    image_dimensions: list[ImageDimensions | None] | None = Field(
        default=None, exclude_if=_omitted_when_none
    )
    files: list[TimelineUploadFile] | None = Field(default=None, exclude_if=_omitted_when_none)


class RuntimeReplyBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["reply"] = "reply"
    text: str
    created_at: str | None = Field(default=None, exclude_if=_omitted_when_none)
    user_facing: bool = True
    publication_key: str | None = Field(default=None, exclude_if=_omitted_when_none)
    activity_pending: bool | None = Field(default=None, exclude_if=_omitted_when_none)


class RuntimeReasoningBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["reasoning"] = "reasoning"
    text: str
    created_at: str | None = Field(default=None, exclude_if=_omitted_when_none)
    reasoning_tokens: int | None = Field(default=None, exclude_if=_omitted_when_none)


class RuntimeToolCallBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["tool_call"] = "tool_call"
    text: str
    created_at: str | None = Field(default=None, exclude_if=_omitted_when_none)
    source: str | None = Field(default=None, exclude_if=_omitted_when_none)
    activity_pending: bool | None = Field(default=None, exclude_if=_omitted_when_none)
    sdk_calls: list[SdkCall] | None = Field(default=None, exclude_if=_omitted_when_none)


class RuntimeToolResultBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["tool_result"] = "tool_result"
    text: str
    created_at: str | None = Field(default=None, exclude_if=_omitted_when_none)


class RuntimeAttachmentBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["attachment"] = "attachment"
    text: str = ""
    created_at: str | None = Field(default=None, exclude_if=_omitted_when_none)
    images: list[str] | None = Field(default=None, exclude_if=_omitted_when_none)
    image_dimensions: list[ImageDimensions | None] | None = Field(
        default=None, exclude_if=_omitted_when_none
    )
    image_captions: list[str] | None = Field(default=None, exclude_if=_omitted_when_none)
    files: list[TimelineUploadFile] | None = Field(default=None, exclude_if=_omitted_when_none)


class RuntimeCompactBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["compact"] = "compact"
    text: str
    created_at: str | None = Field(default=None, exclude_if=_omitted_when_none)
    compact_id: str | None = Field(default=None, exclude_if=_omitted_when_none)
    compact_kind: Literal["summary", "request"] = "summary"


class RuntimeInputAckBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["input_ack"] = "input_ack"
    inbound_id: AgentId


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
    status: Literal["failed"] = "failed"
    reason: str | None = None
    code: Literal["auth", "quota", "transport", "rejected", "delivery_unknown", "execution"]


class RuntimeGapBody(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["history_gap"] = "history_gap"
    reason: Literal["withdrawn", "expired", "unrecoverable"]


RuntimeEventBody = Annotated[
    RuntimeTextBody
    | RuntimeInputBody
    | RuntimeReplyBody
    | RuntimeReasoningBody
    | RuntimeToolCallBody
    | RuntimeToolResultBody
    | RuntimeAttachmentBody
    | RuntimeCompactBody
    | RuntimeInputAckBody
    | RuntimeMembershipBody
    | RuntimeTimingBody
    | RuntimeFaultBody
    | RuntimeGapBody,
    Field(discriminator="type"),
]

TimelineDraftKind = Literal["input", "reply", "reasoning", "tool_call", "tool_result"]


class ActiveDraftBlock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    turn_id: OpaqueId
    block_id: OpaqueId | None = None
    kind: TimelineDraftKind
    delta_seq: ConfirmedSeq
    text: str
    started_at: Timestamp
    ended_at: Timestamp | None
    done: bool = False
    source: str | None = Field(default=None, exclude_if=_omitted_when_none)
    inbound_id: int | None = Field(default=None, exclude_if=_omitted_when_none)
    browser_send_id: str | None = Field(default=None, exclude_if=_omitted_when_none)
    is_error: bool | None = Field(default=None, exclude_if=_omitted_when_none)

    @model_validator(mode="after")
    def validate_times(self) -> Self:
        if self.done and self.ended_at is None:
            raise ValueError("A completed draft block must carry ended_at")
        if self.ended_at is not None and self.ended_at < self.started_at:
            raise ValueError("Draft block ended_at must not precede started_at")
        return self


class RuntimeSourceIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str | None = Field(default=None, exclude_if=_omitted_when_none)
    inbound_id: int | None = Field(default=None, exclude_if=_omitted_when_none)
    block_idx: int | None = Field(default=None, exclude_if=_omitted_when_none)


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
    started_at: Timestamp | None = Field(
        description=(
            "UTC RFC 3339 millisecond timestamp; null when timing is unknown "
            "for a historical or recovered row"
        ),
    )
    ended_at: Timestamp | None = Field(
        description=(
            "UTC RFC 3339 millisecond timestamp; null when timing is unknown "
            "for a historical or recovered row"
        ),
    )
    body_state: RuntimeBodyState
    body: RuntimeEventBody | None = None
    source_identity: RuntimeSourceIdentity | None = Field(
        default=None, exclude_if=_omitted_when_none
    )
    before_pickup_id: AgentId | None = Field(
        default=None,
        exclude_if=_omitted_when_none,
        description=(
            "Inbound input whose pickup was indexed before this provider row although the "
            "provider record places the row before the model read that input."
        ),
    )

    display_key: str | None = Field(
        default=None,
        pattern=r"^[0-9]{19}:(?:[0-9]{19}|~)$",
        exclude_if=_omitted_when_none,
        description=(
            "Gateway-assigned lexicographic position for merging display pages. "
            "Pagination and incremental delivery use seq."
        ),
    )

    @model_validator(mode="after")
    def validate_pickup_order(self) -> Self:
        if self.before_pickup_id is not None and (
            self.provenance is not RuntimeProvenance.PROVIDER or self.turn_id is None
        ):
            raise ValueError("Only a provider row inside a turn can precede a later input pickup")
        return self

    @model_validator(mode="after")
    def validate_body(self) -> Self:
        if (self.started_at is None) != (self.ended_at is None):
            raise ValueError("Event started_at and ended_at must both be set or both be null")
        if (
            self.started_at is not None
            and self.ended_at is not None
            and self.ended_at < self.started_at
        ):
            raise ValueError("Event ended_at must not precede started_at")
        if (self.body_state is RuntimeBodyState.AVAILABLE) != (self.body is not None):
            raise ValueError("Only an available event carries a body")
        if self.body is not None and self.body.type not in {"text", self.kind.value}:
            raise ValueError("The body type must match the event kind")
        if self.kind in {
            RuntimeEventKind.INPUT_ACK,
            RuntimeEventKind.CONTEXT_MEMBERSHIP,
            RuntimeEventKind.TIMING_AMENDMENT,
            RuntimeEventKind.FAULT,
            RuntimeEventKind.HISTORY_GAP,
        } and (self.body is None or self.body.type != self.kind.value):
            raise ValueError("This event kind requires a structured body")
        return self


class BodyIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: ConfirmedSeq
    source_key: SourceKey
