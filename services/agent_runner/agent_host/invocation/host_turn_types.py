from __future__ import annotations

import json
from asyncio import Event
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from operator import not_
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Annotated, Literal
from uuid import UUID

from langchain_core.messages import HumanMessage
from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.context import HostedContext
from base.agents.history.runtime_locators import RecordHarness
from base.agents.inbox.host_write import EXTERNAL_MCP_PRINCIPAL, DeliveryReceipt, OriginPrincipal
from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_received_times
from base.agents.messages.envelope import REPLY_SOURCE, validate_source
from base.agents.messages.inbound import InboundPeer
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.projection import LedgerStatus
from base.lm.system_note import unwrap_system_note
from base.log import logger

HARNESS_HANDOFF_KIND = "harness_handoff"
HARNESS_HANDOFF_DELIVERED_KIND = "harness_handoff_delivered"
QUOTA_WARNING_KIND = "quota_warning"
QUOTA_WARNING_PREFIX = "quota-warning:"
QUOTA_RETRY_KIND = "quota_retry"
QUOTA_RETRY_PREFIX = "quota-retry:"
CHAT_INBOUND_KINDS = frozenset({"chat", QUOTA_RETRY_KIND, HARNESS_HANDOFF_KIND})


type SenderLookup = Callable[[UUID], tuple[str | None, int | None]]

_Reference = Annotated[str, Field(min_length=1, max_length=16384, pattern=r"\S")]
type HostProviderStatus = Literal["refused", "permission_denied", "limit_reached"]
type HostScopeCheck = Callable[[AuthorityState], None]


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
# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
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
    provider_status: HostProviderStatus | None = None
    input_keys: tuple[str, ...] = Field(default=(), exclude_if=not_)
    recommended_skills: tuple[str, ...] = Field(default=(), exclude=True)
    handoff_inbox_id: int | None = Field(default=None, exclude_if=_omit_unset_mode)
    invalid_visibility: bool = Field(default=False, exclude=True)


class ExternalHarnessHandoff(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    from_harness: RecordHarness
    from_provider_home: Path | None = None
    inbox_id: int = Field(gt=0, le=MAX_SEQ)
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
    provider_turn_id: str = Field(min_length=1, max_length=256, pattern=r"\S")
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    alias: Annotated[int, Field(gt=0, le=MAX_SEQ)] | None = None

    @model_validator(mode="after")
    def verify_paths(self) -> ExternalHarnessHandoff:
        if self.from_provider_home is not None and not self.from_provider_home.is_absolute():
            raise ValueError("An external handoff provider home must be absolute")
        return self

    def matches_result(self, result: HostTurnResult) -> bool:
        return (result.harness, result.session_id, result.provider_turn_id) == (
            self.from_harness,
            self.session_id,
            self.provider_turn_id,
        ) and sha256(result.model_dump_json().encode()).hexdigest() == self.result_sha256


# meiva:note
# The inbox kind a turn of the CLI's own was written under before such turns left the inbox
# (`settlement/cli_turns.py`). A row of this kind that a host turn settled stays on the timeline as
# history; one that none did is never admitted and is not shown.
LEGACY_HARNESS_TURN_KIND = "harness_turn"


@dataclass(frozen=True, slots=True)
class QuotaWarningNote:
    text: str
    resets_at: datetime


@dataclass(frozen=True, slots=True)
class HostTurnInput:
    inbound: HostInboundFact
    previous: HostTurnResult | None
    steering: HostChatSteering | None = None
    sender_lookup: SenderLookup | None = None
    opening_notes: tuple[HumanMessage, ...] = ()
    handoff: HostInboundFact | None = None
    quota_warnings: tuple[QuotaWarningNote, ...] = ()
    hosted_context: HostedContext | None = None


def is_quota_warning(fact: HostInboundFact) -> bool:
    return fact.receipt.principal.value == "system" and (
        fact.kind == QUOTA_WARNING_KIND
        or fact.receipt.operation_key.value.startswith(QUOTA_WARNING_PREFIX)
    )


def _operator_source(payload_json: str | None) -> str:
    if payload_json is None:
        return "user"
    payload = object_of(json.loads, payload_json)
    if is_object_dict(payload) and "source" in payload:
        if payload["source"] != REPLY_SOURCE:
            raise ValueError("Invalid operator reply source")
        return REPLY_SOURCE
    return "user"


def inbound_source_from_origin(principal: OriginPrincipal, operation_key: str) -> str:
    source = principal.value
    if source == "operator" or source.startswith("operator:"):
        return "user"
    if source == "system" and operation_key.startswith("reply-visibility:"):
        return "system:reply_visibility"
    if source == "system" and operation_key.startswith("shell-bg-complete:"):
        return f"shell:{operation_key.removeprefix('shell-bg-complete:')}"
    if principal == EXTERNAL_MCP_PRINCIPAL:
        return "external_agent:mcp"
    if source.startswith("external:"):
        return f"agent:{source.removeprefix('external:')}"
    if principal.is_host_schedule():
        schedule_id = inbound_schedule_id(operation_key, owner="node")
        return f"schedule:{schedule_id}" if schedule_id is not None else "system:schedule"
    return source


def inbound_source(fact: HostInboundFact) -> str:
    principal = fact.receipt.principal
    if principal.value.startswith("operator:"):
        source = _operator_source(fact.payload_json)
    elif principal.value == "system" and fact.kind == HARNESS_HANDOFF_KIND:
        source = "system:harness_switch"
    else:
        source = inbound_source_from_origin(principal, fact.receipt.operation_key.value)
    validate_source(source)
    return source


def inbound_schedule_id(operation_key: str, *, owner: str) -> str | None:
    # The schedule engine's operation key binds the fire to the principal's scope.
    match operation_key.split(":", 3):
        case ["schedule", scope, ident, _] if (
            scope == owner and ident.isascii() and ident.isdecimal()
        ):
            return ident
        case _:
            return None


def inbound_peer(source: str, turn: HostTurnInput) -> InboundPeer | None:
    if not source.startswith("agent:"):
        return None
    ident = source.removeprefix("agent:")
    label, alias = None, None
    if turn.sender_lookup is not None and not ident.isdecimal():
        try:
            label, alias = turn.sender_lookup(UUID(ident))
        except (OSError, SQLiteError) as error:
            logger.warning("MMH peer display facts unavailable: {}", type(error).__name__)
    return InboundPeer(
        alias, label, inbound_schedule_id(turn.inbound.receipt.operation_key.value, owner=ident)
    )


def inbound_content(fact: HostInboundFact) -> str:
    # Host stop notes already carry the outer tags in their authoritative inbox content.
    return (
        unwrap_system_note(fact.content)
        if fact.receipt.principal.value == "system"
        else fact.content
    )


def inbound_received_at(conn: Connection, inbox_id: int) -> datetime | None:
    stamp = read_inbound_received_times(conn, (inbox_id,)).get(inbox_id)
    return None if stamp is None else datetime.fromisoformat(stamp)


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


class ProjectedTurnResult(BaseModel):
    """The record identity of a projected turn; it carries no proof digest."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    harness: RecordHarness
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
    provider_turn_id: str = Field(min_length=1, max_length=256, pattern=r"\S")
    provider_status: HostProviderStatus | None = None


def result_turn_key(result: ProjectedTurnResult) -> str:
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
    def provider_status(self) -> HostProviderStatus | None:
        return self.result.provider_status


@dataclass(frozen=True, slots=True)
class ProjectionGap:
    """A record range the projector could not read, recorded without blocking."""

    harness: RecordHarness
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
    harness: RecordHarness,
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
