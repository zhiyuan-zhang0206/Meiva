"""Content-free observations for the opt-in fleet peer activity diagnostic."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

PEER_ACTIVITY_METHOD = "projected-peer-v2"
PEER_ACTIVITY_TAIL = timedelta(seconds=60)
# Keep opt-in peer replies comfortably within the existing 16 MiB peer transport budget.
PEER_ACTIVITY_FACT_LIMIT = 8_000
PEER_ACTIVITY_WIRE_BYTES = 4 << 20

type AgentId = Annotated[UUID, Field(strict=False)]
type ActivityTime = Annotated[AwareDatetime, Field(strict=False)]
type OperationDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type TurnKey = Annotated[str, Field(min_length=1, max_length=768)]
type HarnessName = Literal["meiva", "claude_code", "codex", "antigravity"]
type PeerTurnKind = Literal[
    "pure_peer",
    "birth",
    "interrupt",
    "probe",
    "user_at_start",
    "user_steer",
    "other_mixed",
    "appended",
    "unknown_start",
    "no_peer",
]
type PeerAction = Literal["effective", "uncertain", "substantive", "idle"]
type ReceiptKind = Literal["message", "birth", "interrupt", "probe"]
type PeerRole = Literal["worker", "visible", "other", "unknown"]


class _Fact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class PeerReceipt(_Fact):
    inbox_id: int
    source: AgentId | None
    operation: OperationDigest
    received_at: ActivityTime
    kind: ReceiptKind
    candidate: Literal["progress", "audit_required"]
    turn_key: TurnKey | None
    link: Literal["linked", "outside_window", "stopped", "unlinked"]


class PeerTurn(_Fact):
    turn_key: TurnKey
    started_at: ActivityTime | None
    ended_at: ActivityTime
    harness: HarnessName | None
    kind: PeerTurnKind
    action: PeerAction
    sources: Annotated[tuple[AgentId, ...], Field(max_length=32)]
    last_work_at: ActivityTime | None = None
    followup_work_at: ActivityTime | None = None
    work_observed: bool = False
    last_uncertain_work_at: ActivityTime | None = None


class PeerSend(_Fact):
    turn_key: TurnKey
    sent_at: ActivityTime | None
    ended_at: ActivityTime | None = None
    operation: OperationDigest | None
    recipient: AgentId | Annotated[int, Field(gt=0)] | None


class PeerUsage(_Fact):
    rows: int = 0
    calls: int = 0
    priced: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    reasoning: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: float = 0.0


class PeerUsageBreakdown(_Fact):
    total: PeerUsage = Field(default_factory=PeerUsage)
    exact: PeerUsage = Field(default_factory=PeerUsage)
    estimated: PeerUsage = Field(default_factory=PeerUsage)
    idle_exact: PeerUsage = Field(default_factory=PeerUsage)
    idle_estimated: PeerUsage = Field(default_factory=PeerUsage)
    idle_turns_with_usage: int = 0


class PeerAgentFacts(_Fact):
    agent: AgentId
    parent: AgentId | None
    alias: int | None
    harness: HarnessName | None
    role: PeerRole
    born_at: ActivityTime | None
    receipts: tuple[PeerReceipt, ...] = ()
    turns: tuple[PeerTurn, ...] = ()
    sends: tuple[PeerSend, ...] = ()
    usage: PeerUsageBreakdown = Field(default_factory=PeerUsageBreakdown)


class HostPeerActivity(_Fact):
    method_version: Literal["projected-peer-v2"] = PEER_ACTIVITY_METHOD
    since: ActivityTime | None
    until: ActivityTime
    observed_at: ActivityTime
    agents: Annotated[tuple[PeerAgentFacts, ...], Field(max_length=PEER_ACTIVITY_FACT_LIMIT)] = ()
    dropped_facts: int = 0
    unreadable_databases: int = 0
