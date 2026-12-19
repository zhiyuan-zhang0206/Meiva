from __future__ import annotations

import json
from asyncio import Event
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from operator import not_
from typing import Annotated, Literal

from langchain_core.messages import HumanMessage
from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.context import HostedContext
from base.agents.history.runtime_locators import RecordHarness
from base.agents.inbox.host_write import DeliveryReceipt
from base.agents.inbox.sqlite_store import HostInboundFact
from base.api_contracts.runtime_event import MAX_SEQ
from base.lm.harness.session.transcript.projection import LedgerStatus
from services.agent_runner.agent_host.invocation import host_local as _host_local

_Reference = Annotated[str, Field(min_length=1, max_length=16384, pattern=r"\S")]


class HostTurnStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    RECONCILIATION_REQUIRED = "reconciliation_required"


class HostTurnFailure(StrEnum):
    NOT_SUBMITTED = "not_submitted"
    INTERRUPTED = "interrupted"
    EXECUTION_UNCERTAIN = "execution_uncertain"
    DAEMON_RESTART = "daemon_restart"


class HostTurnNotFoundError(LookupError): ...


class HostTurnNotSubmittedError(RuntimeError): ...


# meiva:note
# Three causal routes settle a turn that did not complete normally (five-station decision,
# Station 2). A refusal before submit raises `HostTurnNotSubmittedError`. A provider that ran the
# input but whose outcome is unknown (a crash, a transport failure, an unconfirmed stop) raises
# `HostTurnOutcomeUnknownError`: the host reaps the writer and reconciles from the record. Only our
# own parser or contract rejecting a provider outcome raises `HostTurnContractError` (or any other
# unexpected error), which quarantines the turn.
class HostTurnOutcomeUnknownError(RuntimeError): ...


class HostTurnContractError(RuntimeError): ...


class HostAgyStopWithoutProjectionError(RuntimeError): ...


class HostTurnInterruptedError(RuntimeError):
    """The provider ended the turn on the host's interrupt; nothing is left to reconcile."""


def _omit_unset_mode(value: object) -> bool:
    return value is None


class HostTurnResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    harness: RecordHarness | Literal["meiva"]
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
    provider_turn_id: str = Field(min_length=1, max_length=256, pattern=r"\S")
    evidence_ref: _Reference
    reply_ref: _Reference | None = None
    reply_mode: Literal["prefix"] | None = Field(default=None, exclude_if=_omit_unset_mode)
    provider_status: _host_local.HostProviderStatus | None = None
    input_keys: tuple[str, ...] = Field(default=(), exclude_if=not_)
    recommended_skills: tuple[str, ...] = Field(default=(), exclude=True)
    handoff_inbox_id: int | None = Field(default=None, exclude_if=_omit_unset_mode)
    invalid_visibility: bool = Field(default=False, exclude=True)


@dataclass(frozen=True, slots=True)
class HostTurnInput:
    inbound: HostInboundFact
    previous: HostTurnResult | None
    steering: HostChatSteering | None = None
    sender_lookup: _host_local.SenderLookup | None = None
    opening_notes: tuple[HumanMessage, ...] = ()
    handoff: HostInboundFact | None = None
    quota_warnings: tuple[_host_local.QuotaWarningNote, ...] = ()
    hosted_context: HostedContext | None = None


@dataclass(frozen=True, slots=True)
class HostChatSteering:
    wake: Event
    reserve: Callable[[], HostTurnInput | None]
    acknowledge: Callable[[str], None]
    reject: Callable[[str], None]
    results: dict[str, HostTurnResult]


@dataclass(frozen=True, slots=True)
class HostTurnRecord:
    inbox_id: int
    inbox_operation_id: str
    receipt_digest: str
    status: HostTurnStatus
    result: HostTurnResult | None = None
    publication_id: int | None = None
    failure_reason: HostTurnFailure | None = None
    cancel_requested: bool = False
    failure_detail: str | None = None

    def matches(self, receipt: DeliveryReceipt) -> bool:
        return (self.inbox_id, self.inbox_operation_id, self.receipt_digest) == (
            receipt.inbox_id,
            receipt.inbox_operation_id,
            receipt.digest,
        )


# The projected-turn cache (step 9, part 2a).
PROJECTION_VERSION = 1


class ProjectedTurnStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class ProjectedTurnFailure(StrEnum):
    INTERRUPTED = "interrupted"
    PROVIDER_FAILED = "provider_failed"


type ProjectedHarness = RecordHarness | Literal["meiva"]


class ProjectedTurnResult(BaseModel):
    """The record or checkpoint identity of a projected turn; it carries no proof digest."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    harness: ProjectedHarness
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
    provider_turn_id: str = Field(min_length=1, max_length=256, pattern=r"\S")
    checkpoint_id: str | None = Field(
        default=None, min_length=1, max_length=256, pattern=r"\S", exclude_if=_omit_unset_mode
    )
    provider_status: _host_local.HostProviderStatus | None = None

    @model_validator(mode="after")
    def check_checkpoint_identity(self) -> ProjectedTurnResult:
        if (self.harness == "meiva") != (self.checkpoint_id is not None):
            raise ValueError(
                "A Meiva harness projected turn requires a checkpoint id; an external record turn has none"
            )
        return self


def result_turn_key(result: ProjectedTurnResult) -> str:
    if result.harness == "meiva":
        return f"meiva:{result.session_id}:{result.provider_turn_id}:{result.checkpoint_id}"
    return f"{result.harness}:{result.session_id}:{result.provider_turn_id}"


def projected_turn_status(status: LedgerStatus) -> ProjectedTurnStatus | None:
    match status:
        case LedgerStatus.COMPLETED:
            return ProjectedTurnStatus.COMPLETED
        case LedgerStatus.FAILED:
            return ProjectedTurnStatus.FAILED
        case LedgerStatus.INTERRUPTED:
            return ProjectedTurnStatus.INTERRUPTED
        case LedgerStatus.OPEN:
            return None


def _check_turn_fields(
    status: ProjectedTurnStatus,
    publication_id: int | None,
    reason: object,
    detail: str | None,
) -> None:
    if publication_id is not None and (
        status is not ProjectedTurnStatus.COMPLETED or not 0 < publication_id <= MAX_SEQ
    ):
        raise ValueError("Only a completed projected turn can carry a valid publication")
    if reason is not None and not isinstance(reason, ProjectedTurnFailure):
        raise ValueError("Unknown projected turn failure reason")
    if status is ProjectedTurnStatus.COMPLETED and (reason is not None or detail is not None):
        raise ValueError("A completed projected turn cannot carry failure data")
    if status is ProjectedTurnStatus.FAILED and reason is None:
        raise ValueError("A failed projected turn needs a failure reason")
    if detail is not None and (reason is None or not detail):
        raise ValueError("Projected failure detail needs a nonempty reason and detail")


@dataclass(frozen=True, slots=True)
class ProjectedTurn:
    turn_key: str
    status: ProjectedTurnStatus
    result: ProjectedTurnResult
    publication_id: int | None = None
    failure_reason: ProjectedTurnFailure | None = None
    failure_detail: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    projection_version: int = PROJECTION_VERSION

    def __post_init__(self) -> None:
        if not self.turn_key or not self.turn_key.strip():
            raise ValueError("A projected turn needs a turn key")
        _check_turn_fields(
            self.status, self.publication_id, self.failure_reason, self.failure_detail
        )
        if type(self.projection_version) is not int or self.projection_version < 1:
            raise ValueError("Invalid projected turn version")
        _ = normalize_projected_timestamp(self.started_at, "started_at")
        _ = normalize_projected_timestamp(self.ended_at, "ended_at")

    @property
    def provider_status(self) -> _host_local.HostProviderStatus | None:
        return self.result.provider_status


@dataclass(frozen=True, slots=True)
class ProjectionGap:
    """A record range the projector could not read, recorded without blocking."""

    harness: ProjectedHarness
    session_id: str | None
    source_ref: str
    detail: str
    observed_at: str

    def __post_init__(self) -> None:
        if not self.source_ref or not self.detail:
            raise ValueError("A projection gap needs its raw-record reference and detail")
        _ = normalize_projected_timestamp(self.observed_at, "observed_at")

    @property
    def gap_key(self) -> str:
        identity = json.dumps(
            [self.harness, self.session_id, self.source_ref, self.detail], separators=(",", ":")
        )
        return sha256(identity.encode()).hexdigest()


def projection_gap(
    harness: ProjectedHarness,
    session_id: str | None,
    source_ref: str,
    detail: str,
    now: datetime,
) -> ProjectionGap:
    observed = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    return ProjectionGap(
        harness, session_id, source_ref, detail or "unreadable record", observed.isoformat()
    )


@dataclass(frozen=True, slots=True)
class TurnObservation:
    """One closed (or, once its writer is gone, interrupted) record turn."""

    result: ProjectedTurnResult
    status: ProjectedTurnStatus
    input_keys: tuple[str, ...] = ()
    origin: Literal["input", "cli"] = "input"
    started_at: str | None = None
    ended_at: str | None = None
    failure_reason: ProjectedTurnFailure | None = None
    failure_detail: str | None = None

    def __post_init__(self) -> None:
        if self.origin == "input" and not self.input_keys:
            raise ValueError("An input-origin turn needs at least one inbox input")
        _check_turn_fields(self.status, None, self.failure_reason, self.failure_detail)
        _ = normalize_projected_timestamp(self.started_at, "started_at")
        _ = normalize_projected_timestamp(self.ended_at, "ended_at")

    @property
    def turn_key(self) -> str:
        return result_turn_key(self.result)


@dataclass(frozen=True, slots=True)
class RecordScan:
    turns: tuple[TurnObservation, ...] = ()
    gaps: tuple[ProjectionGap, ...] = ()


@dataclass(frozen=True, slots=True)
class ProjectionFollow:
    written: tuple[str, ...] = ()
    gaps: tuple[ProjectionGap, ...] = ()


def normalize_projected_timestamp(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"Invalid projected turn {name}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"Invalid projected turn {name}") from error
    if parsed.utcoffset() is None:
        raise ValueError(f"Projected turn {name} must be timezone-aware")
    return parsed.astimezone(UTC).isoformat()
