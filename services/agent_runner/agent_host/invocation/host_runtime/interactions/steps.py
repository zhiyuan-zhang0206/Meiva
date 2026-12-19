from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.host_write import NotCurrentHostError
from base.agents.to_user.steps.host_store import read_agent_steps, write_agent_steps
from base.api_contracts.user_delivery import AgentStepsSnapshot, StepItemIn
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
)

from .operator_contracts import OperatorAgentTarget, operator_json

type StepsClaimCheck = Callable[[Connection], None]


@dataclass(frozen=True, slots=True)
class HostSteps:
    writes: HostLocalWrites
    now: Callable[[], datetime]

    def read(self, agent: UUID, authorize: HostScopeCheck | None = None) -> AgentStepsSnapshot:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            return read_agent_steps(conn).to_snapshot()

    def set(
        self,
        agent: UUID,
        items: Sequence[StepItemIn],
        authorize: StepsClaimCheck,
        *,
        goal: str | None = None,
    ) -> AgentStepsSnapshot:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Steps require the current writable Host")
            authorize(conn)
            return write_agent_steps(conn, items, goal=goal, now=self.now())


def apply_operator_steps(
    steps: HostSteps | None,
    require_agent: Callable[[UUID], UUID],
    *,
    agent: UUID,
    body: bytes,
    authorize: HostScopeCheck,
) -> tuple[int, bytes, str]:
    query = OperatorAgentTarget.model_validate_json(body)
    if query.agent != agent:
        raise ValueError("operator steps target a different Agent")
    if steps is None:
        return operator_json(404, {"error": "steps are unavailable"})
    _ = require_agent(agent)
    snapshot = steps.read(agent, authorize)
    return operator_json(200, snapshot.model_dump(mode="json"))
