from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.agents.to_user.steps.owner_store import read_agent_steps, write_agent_steps
from base.api_contracts.user_delivery import AgentStepsSnapshot, StepItemIn
from services.agent_runner.agent_host.invocation.owner_local import (
    OwnerLocalWrites,
    OwnerScopeCheck,
)

from .operator_contracts import OperatorAgentTarget, operator_json

type StepsClaimCheck = Callable[[Connection, int], None]


@dataclass(frozen=True, slots=True)
class OwnerSteps:
    writes: OwnerLocalWrites
    now: Callable[[], datetime]

    def read(self, agent: UUID, authorize: OwnerScopeCheck | None = None) -> AgentStepsSnapshot:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            return read_agent_steps(conn).to_snapshot()

    def set(
        self, agent: UUID, items: Sequence[StepItemIn], authorize: StepsClaimCheck
    ) -> AgentStepsSnapshot:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            generation = state.placement.generation
            if not state.writable:
                raise NotCurrentOwnerError("Steps require the current writable Owner")
            authorize(conn, generation)
            return write_agent_steps(conn, items, now=self.now())


def apply_operator_steps(
    steps: OwnerSteps | None,
    require_agent: Callable[[UUID], UUID],
    *,
    agent: UUID,
    body: bytes,
    authorize: OwnerScopeCheck,
) -> tuple[int, bytes, str]:
    query = OperatorAgentTarget.model_validate_json(body)
    if query.agent != agent:
        raise ValueError("operator steps target a different Agent")
    if steps is None:
        return operator_json(404, {"error": "steps are unavailable"})
    _ = require_agent(agent)
    snapshot = steps.read(agent, authorize)
    return operator_json(200, snapshot.model_dump(mode="json"))
