from __future__ import annotations

from asyncio import Event
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from operator import not_
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.history.runtime_locators import RecordHarness
from base.agents.inbox.host_write import DeliveryReceipt
from base.agents.inbox.sqlite_store import HostInboundFact
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.status import HostTurnFailure, HostTurnFailureCause, HostTurnStatus
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import ClusterTrust

_Reference = Annotated[str, Field(min_length=1, max_length=16384, pattern=r"\S")]
type HostProviderStatus = Literal["refused", "permission_denied", "limit_reached"]
type HostScopeCheck = Callable[[ClusterTrust, AuthorityState], None]


class _ProviderTurnError(RuntimeError):
    """A provider outcome that carries the provider error its adapter recognised, if any."""

    def __init__(self, detail: str, *, cause: HostTurnFailureCause | None = None) -> None:
        super().__init__(detail)
        if cause is HostTurnFailureCause.HOST_STOP:
            raise ValueError("a provider outcome cannot carry a host stop")
        self.cause = cause


class HostTurnNotSubmittedError(_ProviderTurnError): ...


# meiva:note
# Three causal routes settle a turn that did not complete normally (five-station decision,
# Station 2). A refusal before submit raises `HostTurnNotSubmittedError`. A provider that ran the
# input but whose outcome is unknown (a crash, a transport failure, an unconfirmed stop) raises
# `HostTurnOutcomeUnknownError`: the host reaps the writer and reconciles from the record. Only our
# own parser or contract rejecting a provider outcome raises `HostTurnContractError` (or any other
# unexpected error), which quarantines the turn.
# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
class HostTurnOutcomeUnknownError(_ProviderTurnError): ...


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


class ExternalHarnessHandoff(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    from_harness: RecordHarness
    from_provider_home: Path | None = None
    generation: int = Field(ge=0, le=MAX_SEQ)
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
class HostTurnInput:
    inbound: HostInboundFact
    generation: int
    previous: HostTurnResult | None
    steering: HostChatSteering | None = None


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
    generation: int
    status: HostTurnStatus
    result: HostTurnResult | None = None
    publication_id: int | None = None
    failure_reason: HostTurnFailure | None = None
    cancel_requested: bool = False
    failure_detail: str | None = None
    failure_cause: HostTurnFailureCause | None = None

    def matches(self, receipt: DeliveryReceipt) -> bool:
        return (self.inbox_id, self.inbox_operation_id, self.receipt_digest) == (
            receipt.inbox_id,
            receipt.inbox_operation_id,
            receipt.digest,
        )
