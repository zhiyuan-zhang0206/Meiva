"""Operator exit for a turn parked in `RECONCILIATION_REQUIRED`, without provider proof."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

from base.agents.inbox.host_write import AgentFrozenError
from services.agent_runner.agent_host.invocation.host_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnGenerationMismatchError,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import validate_claim
from services.agent_runner.agent_host.invocation.host_turn_store import (
    finish_steered_group,
    has_turn_schema,
    latest_turn,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnRecord,
    HostTurnStatus,
)


def settle_unresolved(
    turns: HostTurnExecutor, agent: UUID, inbox_id: int, *, generation: int, dry_run: bool = False
) -> HostTurnRecord:
    """Settle the parked turn FAILED/INTERRUPTED and wake the agent so queued input is claimed.

    Needs no provider proof, so it also covers generation-0 turns the reconcile verifiers cannot
    prove. This is the operator's unquarantine: the turn's effects stay unknown, the lane is freed.
    """
    with turns.writes.local_turn_transaction(agent, write=not dry_run) as (conn, state):
        if not state.writable:
            raise AgentFrozenError(f"agent {agent} is frozen for transfer; retry later")
        current = latest_turn(conn) if has_turn_schema(conn) else None
        if current is None or current.inbox_id != inbox_id:
            raise HostTurnNotFoundError("owner turn has no matching claim")
        validate_claim(conn, agent, current, current_generation=state.placement.generation)
        if generation != current.generation or generation != state.placement.generation:
            raise HostTurnGenerationMismatchError("owner turn belongs to another generation")
        if current.status is not HostTurnStatus.RECONCILIATION_REQUIRED:
            raise LookupError("turn is not awaiting reconciliation")
        if has_native_admission(conn, inbox_id):
            raise ValueError("An admitted Native turn requires checkpoint reconciliation")
        terminal = replace(
            current, status=HostTurnStatus.FAILED, failure_reason=HostTurnFailure.INTERRUPTED
        )
        if dry_run:
            return terminal
        settled = finish_steered_group(
            conn, current, terminal, turns.finish, settle_unconfirmed_interrupted=True
        )
    turns.record_external_settlement(agent, settled)
    return settled
