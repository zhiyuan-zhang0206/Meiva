from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from base.agents.history.runtime_locators import RecordHarness
from base.agents.inbox.owner_write import DeliveryReceipt
from base.agents.inbox.sqlite_store import OwnerInboundFact
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import ClusterTrust

_Reference = Annotated[str, Field(min_length=1, max_length=16384, pattern=r"\S")]
type OwnerProviderStatus = Literal["refused", "permission_denied", "limit_reached"]
MAX_OWNER_WORK_STEPS = 64

type OwnerWorkName = Literal[
    "Read file",
    "List files",
    "Read webpage",
    "Search",
    "Run command",
    "Edit file",
    "Write file",
    "Web search",
    "Use MCP tool",
    "Delegate",
    "Tool",
]


class OwnerWorkStep(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    id: str = Field(pattern=r"^[1-9][0-9]?$", max_length=2)
    name: OwnerWorkName
    status: Literal["running", "completed", "failed"]


type OwnerScopeCheck = Callable[[ClusterTrust, AuthorityState], None]


class OwnerTurnStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    RECONCILIATION_REQUIRED = "reconciliation_required"


class OwnerTurnFailure(StrEnum):
    NOT_SUBMITTED = "not_submitted"
    INTERRUPTED = "interrupted"
    EXECUTION_UNCERTAIN = "execution_uncertain"
    DAEMON_RESTART = "daemon_restart"


class OwnerTurnNotSubmittedError(RuntimeError): ...


def _omit_unset_mode(value: object) -> bool:
    return value is None


class OwnerTurnResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    harness: RecordHarness | Literal["meiva"]
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
    provider_turn_id: str = Field(min_length=1, max_length=256, pattern=r"\S")
    evidence_ref: _Reference
    reply_ref: _Reference | None = None
    reply_mode: Literal["prefix"] | None = Field(default=None, exclude_if=_omit_unset_mode)
    provider_status: OwnerProviderStatus | None = None


@dataclass(frozen=True, slots=True)
class OwnerTurnInput:
    inbound: OwnerInboundFact
    generation: int
    previous: OwnerTurnResult | None


@dataclass(frozen=True, slots=True)
class OwnerTurnRecord:
    inbox_id: int
    inbox_operation_id: str
    receipt_digest: str
    generation: int
    status: OwnerTurnStatus
    result: OwnerTurnResult | None = None
    publication_id: int | None = None
    failure_reason: OwnerTurnFailure | None = None
    cancel_requested: bool = False

    def matches(self, receipt: DeliveryReceipt) -> bool:
        return (self.inbox_id, self.inbox_operation_id, self.receipt_digest) == (
            receipt.inbox_id,
            receipt.inbox_operation_id,
            receipt.digest,
        )
