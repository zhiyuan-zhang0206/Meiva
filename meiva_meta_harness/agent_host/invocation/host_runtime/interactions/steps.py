from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.user_delivery import AgentStepsSnapshot, StepItemIn
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.to_user.steps.host_store import read_agent_steps, write_agent_steps

type StepsClaimCheck = Callable[[Connection], None]


@dataclass(frozen=True, slots=True)
class HostSteps:
    writes: HostLocalWrites
    now: Callable[[], datetime]
    notify: Callable[[UUID], None] | None = None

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
            snapshot = write_agent_steps(conn, items, goal=goal, now=self.now())
        if self.notify is not None:
            self.notify(agent)
        return snapshot
