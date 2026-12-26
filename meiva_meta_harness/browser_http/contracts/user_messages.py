# meiva:note
# Wire contracts for cross-host read-only user message queries (`POST /api/user-messages`,
# `/peer/user-messages`, and `meiva agents user-messages`).
# meiva:link docs/conventions/architecture/wire-contracts.md

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.runtime_event import UnavailableHosts

USER_MESSAGES_PEER_PATH = "/peer/user-messages"
USER_MESSAGES_DEFAULT_LIMIT = 5_000
USER_MESSAGES_MAX_LIMIT = 50_000

type UserMessageKind = Literal["user", "question_answer"]
type _LenientAwareDatetime = Annotated[AwareDatetime, Field(strict=False)]
type _LenientUUID7 = Annotated[UUID7, Field(strict=False)]


def _normalize_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _validate_host_name(host: str) -> None:
    if not host or host.strip() != host or len(host) > 128:
        raise ValueError("host must be a non-empty trimmed name of at most 128 characters")


class UserMessageRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    host: str
    agent: _LenientUUID7
    alias: int | None
    label: str | None
    inbox_id: int
    kind: UserMessageKind
    principal: str
    operation_key: str
    received_at: _LenientAwareDatetime
    text: str


class UserMessagesQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    since: _LenientAwareDatetime | None = None
    since_by_host: dict[str, _LenientAwareDatetime] = Field(default_factory=dict)
    limit_per_host: Annotated[int, Field(ge=1, le=USER_MESSAGES_MAX_LIMIT)] = (
        USER_MESSAGES_DEFAULT_LIMIT
    )

    @model_validator(mode="after")
    def _validate_hosts(self) -> Self:
        for host in self.since_by_host:
            _validate_host_name(host)
        return self

    def since_for(self, host: str) -> datetime | None:
        raw = self.since_by_host.get(host, self.since)
        return None if raw is None else _normalize_utc(raw)


class UserMessagesSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    observed_at: _LenientAwareDatetime
    messages: tuple[UserMessageRecord, ...]
    host_watermarks: dict[str, _LenientAwareDatetime | None]
    unavailable_hosts: UnavailableHosts


class UserMessagesPeerEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    since: _LenientAwareDatetime | None = None
    since_by_host: dict[str, _LenientAwareDatetime] = Field(default_factory=dict)
    limit: Annotated[int, Field(ge=1, le=USER_MESSAGES_MAX_LIMIT)] = USER_MESSAGES_DEFAULT_LIMIT
    sender_host: Annotated[str, Field(min_length=1, max_length=128)]

    @model_validator(mode="after")
    def _validate_hosts(self) -> Self:
        _validate_host_name(self.sender_host)
        for host in self.since_by_host:
            _validate_host_name(host)
        return self

    def since_for(self, host: str) -> datetime | None:
        raw = self.since_by_host.get(host, self.since)
        return None if raw is None else _normalize_utc(raw)
