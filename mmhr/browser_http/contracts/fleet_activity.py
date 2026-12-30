# meiva:note
# Wire contracts for cross-host read-only fleet activity queries (`POST /api/fleet/activity`,
# `/peer/fleet-activity`, and `meiva agents fleet-activity`). Single unified query carrying
# user messages, spawn counts, turn counts, active work time, usage/cost aggregates, top agents,
# and failed turn samples over one half-open UTC window `(since, effective_until]`.
# meiva:link docs/conventions/architecture/wire-contracts.md

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.host.agents.peer_activity import HostPeerActivity
from base.api_contracts.runtime.events import UnavailableHosts

FLEET_ACTIVITY_PEER_PATH = "/peer/fleet-activity"
FLEET_ACTIVITY_DEFAULT_LIMIT = 5_000
FLEET_ACTIVITY_MAX_LIMIT = 50_000
FLEET_ACTIVITY_DEFAULT_SAMPLES = 20
FLEET_ACTIVITY_MAX_SAMPLES = 100

type UserMessageKind = Literal["user", "question_answer"]
type FailedTurnStatus = Literal["failed", "interrupted"]
type _LenientAwareDatetime = Annotated[AwareDatetime, Field(strict=False)]
type _LenientUUID7 = Annotated[UUID7, Field(strict=False)]


def _omit_empty(value: object) -> bool:
    return not value


def _omit_none(value: object) -> bool:
    return value is None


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
    after_inline_question: bool = Field(default=False, exclude_if=_omit_empty)


class HostActivityMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    user_messages: int = 0
    spawned_agents: int = 0
    turns: int = 0
    failed_turns: int = 0
    active_work_seconds: float = 0.0
    model_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_reasoning: int = 0
    cache_read: int = 0
    cost_usd: float = 0.0
    messages_truncated: bool = False


class ActivityTotals(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    user_messages: int = 0
    spawned_agents: int = 0
    turns: int = 0
    failed_turns: int = 0
    active_work_seconds: float = 0.0
    model_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_reasoning: int = 0
    cache_read: int = 0
    cost_usd: float = 0.0


class AgentActivitySummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    host: str
    agent: _LenientUUID7
    alias: int | None
    label: str | None
    user_messages: int
    turns: int
    failed_turns: int
    active_work_seconds: float
    model_calls: int
    tokens_in: int
    tokens_out: int
    cache_read: int
    cost_usd: float


class FailedTurnSample(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    host: str
    agent: _LenientUUID7
    alias: int | None
    label: str | None
    turn_key: str
    status: FailedTurnStatus
    started_at: _LenientAwareDatetime | None
    ended_at: _LenientAwareDatetime


class FleetActivityQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    since: _LenientAwareDatetime | None = None
    since_by_host: dict[str, _LenientAwareDatetime] = Field(default_factory=dict)
    exclude_agents: Annotated[tuple[_LenientUUID7, ...], Field(strict=False)] = ()
    include_messages: bool = True
    include_peer_activity: bool = Field(default=False, exclude_if=_omit_empty)
    peer_exclude_agent: _LenientUUID7 | Annotated[int, Field(gt=0)] | None = Field(
        default=None, exclude_if=_omit_none
    )
    limit_per_host: Annotated[int, Field(ge=1, le=FLEET_ACTIVITY_MAX_LIMIT)] = (
        FLEET_ACTIVITY_DEFAULT_LIMIT
    )
    top_agents_limit: Annotated[int, Field(ge=0, le=FLEET_ACTIVITY_MAX_SAMPLES)] = (
        FLEET_ACTIVITY_DEFAULT_SAMPLES
    )
    failed_turns_limit: Annotated[int, Field(ge=0, le=FLEET_ACTIVITY_MAX_SAMPLES)] = (
        FLEET_ACTIVITY_DEFAULT_SAMPLES
    )

    @model_validator(mode="after")
    def _validate_hosts(self) -> Self:
        for host in self.since_by_host:
            _validate_host_name(host)
        return self

    def since_for(self, host: str) -> datetime | None:
        raw = self.since_by_host.get(host, self.since)
        return None if raw is None else _normalize_utc(raw)


class FleetActivitySnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    observed_at: _LenientAwareDatetime
    messages: tuple[UserMessageRecord, ...]
    metrics_by_host: dict[str, HostActivityMetrics]
    totals: ActivityTotals
    top_agents: tuple[AgentActivitySummary, ...]
    failed_turn_samples: tuple[FailedTurnSample, ...]
    host_watermarks: dict[str, _LenientAwareDatetime]
    unavailable_hosts: UnavailableHosts
    peer_activity: dict[str, HostPeerActivity] = Field(default_factory=dict, exclude_if=_omit_empty)


class FleetActivityPeerEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    since: _LenientAwareDatetime | None = None
    since_by_host: dict[str, _LenientAwareDatetime] = Field(default_factory=dict)
    exclude_agents: Annotated[tuple[_LenientUUID7, ...], Field(strict=False)] = ()
    include_messages: bool = True
    include_peer_activity: bool = Field(default=False, exclude_if=_omit_empty)
    peer_exclude_agent: _LenientUUID7 | Annotated[int, Field(gt=0)] | None = Field(
        default=None, exclude_if=_omit_none
    )
    limit_per_host: Annotated[int, Field(ge=1, le=FLEET_ACTIVITY_MAX_LIMIT)] = (
        FLEET_ACTIVITY_DEFAULT_LIMIT
    )
    top_agents_limit: Annotated[int, Field(ge=0, le=FLEET_ACTIVITY_MAX_SAMPLES)] = (
        FLEET_ACTIVITY_DEFAULT_SAMPLES
    )
    failed_turns_limit: Annotated[int, Field(ge=0, le=FLEET_ACTIVITY_MAX_SAMPLES)] = (
        FLEET_ACTIVITY_DEFAULT_SAMPLES
    )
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
