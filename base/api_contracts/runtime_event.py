from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)

MAX_SEQ = 2**63 - 1
# A numeric Agent alias is a JSON number that the browser and the app's JavaScript read as one
# IEEE-754 double, so the wire contract keeps it inside the exactly representable range.
MAX_SAFE_INTEGER = 2**53 - 1
AgentId = Annotated[int, Field(strict=True, gt=0, le=MAX_SEQ)]
type AgentAlias = Annotated[int, Field(gt=0, le=MAX_SAFE_INTEGER)]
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


def require_integer_version(value: object) -> int:
    if type(value) is not int:
        raise ValueError("A wire version must be an integer")
    return value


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


class BodyIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: ConfirmedSeq
    source_key: SourceKey
