from __future__ import annotations

import json
from asyncio import Event
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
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
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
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
type HostScopeCheck = Callable[[ClusterTrust, AuthorityState], None]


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
