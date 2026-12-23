"""Durable turn identities and observations read from harness records."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.harness.arp.jsonl import CallUsage, CommittedTurn
from base.api_contracts.runtime_locators import RecordHarness
from base.lm.harness.session.transcript.projection import LedgerStatus


def _omit_unset_mode(value: object) -> bool:
    return value is None


PROJECTION_VERSION = 2


class ProjectedTurnStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class ProjectedTurnFailure(StrEnum):
    INTERRUPTED = "interrupted"
    PROVIDER_FAILED = "provider_failed"


_INPUT_REF = "input:"

type ProjectedHarness = RecordHarness | Literal["meiva"]
type HostProviderStatus = Literal["refused", "permission_denied", "limit_reached"]


class ProjectedTurnResult(BaseModel):
    """The record or checkpoint identity of a projected turn; it carries no proof digest."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    harness: ProjectedHarness
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
    provider_turn_id: str = Field(min_length=1, max_length=256, pattern=r"\S")
    checkpoint_id: str | None = Field(
        default=None, min_length=1, max_length=256, pattern=r"\S", exclude_if=_omit_unset_mode
    )
    provider_status: HostProviderStatus | None = None
    meiva_reply: str | None = Field(default=None, exclude_if=_omit_unset_mode)

    @model_validator(mode="after")
    def check_checkpoint_identity(self) -> ProjectedTurnResult:
        if self.harness != "meiva" and self.checkpoint_id is not None:
            raise ValueError("An external record turn has no checkpoint id")
        return self


# The key and token shapes a provider can quote back in its error text.
_KEY = re.compile(r"\b(?:[srp]k[-_]|AIza|ya29\.|eyJ|Bearer\s+)[^\s\"',;)]{4,}")


def mask_keys(text: str | None) -> str | None:
    """A harness's own error text, for the timeline, without the keys it may quote."""
    return None if text is None else _KEY.sub("***", text)


def result_turn_key(result: ProjectedTurnResult) -> str:
    if result.harness == "meiva":
        return f"meiva:{result.session_id}:{result.provider_turn_id}:{result.checkpoint_id}"
    return f"{result.harness}:{result.session_id}:{result.provider_turn_id}"


def _check_checkpoint(status: ProjectedTurnStatus, result: ProjectedTurnResult) -> None:
    # A turn that failed before its final checkpoint has none.
    if (
        result.harness == "meiva"
        and result.checkpoint_id is None
        and status is not ProjectedTurnStatus.FAILED
    ):
        raise ValueError("A Meiva Harness turn that did not fail requires a checkpoint id")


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
    reply_item_id: str | None,
    reason: object,
    detail: str | None,
) -> None:
    if reply_item_id is not None and (
        status is not ProjectedTurnStatus.COMPLETED or not reply_item_id
    ):
        raise ValueError("Only a completed projected turn can carry a valid reply item id")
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
    reply_item_id: str | None = None
    failure_reason: ProjectedTurnFailure | None = None
    failure_detail: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    projection_version: int = PROJECTION_VERSION
    origin: Literal["input", "harness"] = "input"

    def __post_init__(self) -> None:
        if self.turn_key != result_turn_key(self.result):
            raise ValueError("A projected turn key must match its record identity")
        if self.origin not in ("input", "harness"):
            raise ValueError("Unknown projected turn origin")
        _check_turn_fields(
            self.status, self.reply_item_id, self.failure_reason, self.failure_detail
        )
        _check_checkpoint(self.status, self.result)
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
    def unfinished_input(self) -> str | None:
        """The key of the read input whose turn has no recorded end."""
        ref = self.source_ref
        return ref.removeprefix(_INPUT_REF) if ref.startswith(_INPUT_REF) else None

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


def unfinished_input_gap(
    harness: ProjectedHarness, session_id: str | None, key: str, now: datetime
) -> ProjectionGap:
    return projection_gap(
        harness,
        session_id,
        f"{_INPUT_REF}{key}",
        "The host ended while the Agent was working on a message, so that turn has no final reply. "
        "The message was not run again.",
        now,
    )


@dataclass(frozen=True, slots=True)
class TurnObservation:
    """One closed (or, once its writer is gone, interrupted) record turn."""

    result: ProjectedTurnResult
    status: ProjectedTurnStatus
    input_keys: tuple[str, ...] = ()
    origin: Literal["input", "harness"] = "input"
    started_at: str | None = None
    ended_at: str | None = None
    failure_reason: ProjectedTurnFailure | None = None
    failure_detail: str | None = None
    committed: CommittedTurn | None = None

    def __post_init__(self) -> None:
        if self.origin not in ("input", "harness"):
            raise ValueError("Unknown projected turn origin")
        if self.origin == "input" and not self.input_keys:
            raise ValueError("An input-origin turn needs at least one inbox input")
        _check_turn_fields(self.status, None, self.failure_reason, self.failure_detail)
        _check_checkpoint(self.status, self.result)
        _ = normalize_projected_timestamp(self.started_at, "started_at")
        _ = normalize_projected_timestamp(self.ended_at, "ended_at")

    @property
    def turn_key(self) -> str:
        return result_turn_key(self.result)


@dataclass(frozen=True, slots=True)
class RecordScan:
    turns: tuple[TurnObservation, ...] = ()
    gaps: tuple[ProjectionGap, ...] = ()
    calls: tuple[CallUsage, ...] = ()
    """Model calls the record holds beside its turns; an external harness's turns carry their own."""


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


def observe_faulted_turn(
    harness: ProjectedHarness,
    session_id: str,
    turn_id: str,
    input_keys: tuple[str, ...],
    detail: str,
    now: datetime,
) -> TurnObservation:
    """A turn the harness ended with an error that its record does not hold."""
    return TurnObservation(
        ProjectedTurnResult(
            harness=harness, session_id=session_id, provider_turn_id=f"fault:{turn_id}"
        ),
        ProjectedTurnStatus.FAILED,
        input_keys,
        ended_at=now.isoformat(),
        failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
        failure_detail=detail,
    )


def observe_meiva_turn(committed: CommittedTurn) -> TurnObservation:
    status = ProjectedTurnStatus(committed.status)
    return TurnObservation(
        ProjectedTurnResult(
            harness="meiva",
            session_id=committed.ref.session_id,
            provider_turn_id=committed.ref.turn_id,
            checkpoint_id=committed.ref.checkpoint_id,
            meiva_reply=committed.reply,
        ),
        status,
        committed.input_keys,
        "input" if committed.inputs else "harness",
        started_at=None if committed.started_at is None else committed.started_at.isoformat(),
        ended_at=committed.ended_at.isoformat(),
        failure_reason={
            ProjectedTurnStatus.COMPLETED: None,
            ProjectedTurnStatus.INTERRUPTED: ProjectedTurnFailure.INTERRUPTED,
            ProjectedTurnStatus.FAILED: ProjectedTurnFailure.PROVIDER_FAILED,
        }[status],
        committed=committed,
    )
