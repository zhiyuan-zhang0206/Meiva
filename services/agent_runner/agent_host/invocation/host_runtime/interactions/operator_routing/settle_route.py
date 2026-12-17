"""`POST /host-local/settle`: the operator exit for a turn stuck in reconciliation_required."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_settle import settle_unresolved
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnResult,
)

from ..operator_contracts import (
    JSONAnswer,
    OperatorReconcileTurn,
    OperatorSettleTurn,
    operator_json,
)
from ..timeline_turn import reconcile_operator_turn


async def settle_route(
    turns: HostTurnExecutor, require_agent: Callable[[UUID], UUID], body: bytes
) -> JSONAnswer:
    query = OperatorSettleTurn.model_validate_json(body)
    agent = require_agent(query.agent)
    try:
        settled = await asyncio.to_thread(
            settle_unresolved,
            turns,
            agent,
            int(query.inbox_id),
            dry_run=query.dry_run,
        )
    except HostTurnNotFoundError:
        raise
    except LookupError:
        return operator_json(409, {"error": "turn is not awaiting reconciliation"})
    reason = settled.failure_reason
    return operator_json(
        200,
        {
            "agent": str(agent),
            "inbox_id": str(settled.inbox_id),
            "status": settled.status.value,
            "failure_reason": None if reason is None else reason.value,
            "dry_run": query.dry_run,
        },
    )


async def reconcile_route(
    turns: HostTurnExecutor,
    agents: Mapping[UUID, Harness],
    require_agent: Callable[[UUID], UUID],
    operator: str,
    prove: Callable[[UUID, str, str | None, str], HostTurnResult] | None,
    interrupt: Callable[..., Awaitable[tuple[HostTurnRecord, str]]] | None,
    body: bytes,
) -> JSONAnswer:
    query = OperatorReconcileTurn.model_validate_json(body)
    agent = require_agent(query.agent)
    generation = await asyncio.to_thread(_current_generation, turns, agent)
    return await reconcile_operator_turn(
        turns, agents[agent], agent, operator, query, generation, prove=prove, interrupt=interrupt
    )


# meiva:note
# The operator names a turn by agent and inbox id only, and a quarantined turn always has an exit:
# settle and the Codex / Claude Code proof accept the agent's quarantined turn whatever placement
# claimed it. Only the Antigravity interruption ledger is signed for a placement, so the host
# reads the current one for it here instead of asking the operator.
def _current_generation(turns: HostTurnExecutor, agent: UUID) -> int:
    with turns.writes.local_turn_transaction(agent, write=False) as (_, state):
        return state.placement.generation
