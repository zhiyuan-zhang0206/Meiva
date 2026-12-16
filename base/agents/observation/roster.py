"""Bounded agent directory and live-tree reads.

Cards contain scalar state only. The live tree is one database statement:
current cards plus unique ancestor links.
History uses descending-ID keyset pages; no implicit list-all operation exists.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, NonNegativeInt

from base.agents.observation.evidence import (
    AgentAvailability,
    AgentObservation,
)
from base.api_contracts.agent_contract import (
    AgentStatus,
    Harness,
    HarnessCapabilities,
    LivenessState,
)
from base.api_contracts.runtime_event import ConfirmedSeq, Seq


def _omit_none(value: object) -> bool:
    return value is None


class AgentLineage(BaseModel):
    """Immutable relationship facts needed to walk a visible node's ancestors."""

    agent_id: int
    spawner: str
    fork_source_agent_id: int | None


# meiva:note
# Scalar list state; selected-agent details and question bodies are separate reads.
class _ScalarAgentCard(AgentLineage):
    display_to_user: bool = True
    active_schedules_count: NonNegativeInt = 0
    active_shells_count: NonNegativeInt = 0
    active_workers_count: NonNegativeInt = 0
    status: AgentStatus
    harness: Harness
    capabilities: HarnessCapabilities
    spawned_at: datetime
    last_active_at: datetime
    last_inbound_at: datetime
    label: str | None
    machine: str
    supports_vision: bool | None
    # meiva:note
    # The model and reasoning effort the agent's own calls run with, resolved from its pins at
    # read time so a withdrawn model id and an unpinned effort both read as what the agent will
    # actually use. `None` = the model catalog was unavailable for this read.
    llm_model: str | None
    reasoning_effort: str | None
    liveness_state: LivenessState
    availability: AgentAvailability | None = None
    observation: AgentObservation
    has_pending_question: bool
    has_unread_user_messages: bool = False
    # meiva:note
    # Same three states as the snapshot (task #5616): None = running / never recorded
    # (the built-in meiva loop has no child), 0 = normal exit, non-zero = abnormal.
    harness_exit_code: int | None = None
    harness_exit_at: datetime | None = None


class AgentCard(_ScalarAgentCard):
    agent_uuid: UUID | None = Field(default=None, exclude_if=_omit_none)
    manual_unread_revision: ConfirmedSeq | None = None


class AgentDirectoryCard(_ScalarAgentCard):
    permanent_reject_streak: int = 0
    last_permanent_reject_reason: str | None = None


class AgentDirectoryPage(BaseModel):
    """One newest-first directory page; the cursor is the last returned agent ID."""

    agents: list[AgentDirectoryCard]
    next_cursor: int | None


class RosterNodeState(BaseModel):
    watermark: Seq | None
    liveness_state: LivenessState


class AgentRoster(BaseModel):
    """A coherent live tree. Ancestors carry links, never historical agent details."""

    agents: list[AgentCard]
    ancestors: list[AgentLineage]
    nodes: dict[str, RosterNodeState] | None = Field(default=None, exclude_if=_omit_none)


class MeivaWorker(BaseModel):
    id: int | None = None
    external_id: str | None = None
    source: Literal["platform", "harness"] = "platform"
    label: str | None
    status: AgentStatus
    harness: Harness
    last_active_at: datetime | None = None
    started_at: datetime | None = None
    active_shells_count: NonNegativeInt = 0
    active_schedules_count: NonNegativeInt = 0
    active_workers_count: NonNegativeInt = 0






















