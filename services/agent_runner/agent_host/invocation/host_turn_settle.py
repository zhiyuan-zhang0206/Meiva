"""Operator exit for a turn parked in `RECONCILIATION_REQUIRED`, without provider proof."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from uuid import UUID

from base.agents.inbox.host_write import NotCurrentHostError
from services.agent_runner.agent_host.invocation.host_local import require_managed
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import require_claim_receipt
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
    turns: HostTurnExecutor, agent: UUID, inbox_id: int, *, dry_run: bool = False
) -> HostTurnRecord:
    """Settle the parked turn FAILED/INTERRUPTED and wake the agent so queued input is claimed.

    Needs no provider proof, so it also covers Native turns the reconcile
    verifiers cannot prove. This is the operator's "confirm interrupted and unlock" for a
    quarantined turn: its effects stay unknown, the lane is freed, the input is never replayed.
    """
    with turns.writes.local_turn_transaction(agent, write=not dry_run) as (conn, state):
        require_managed(conn)
        if not state.writable:
            raise NotCurrentHostError(f"agent {agent} is not active on this host; re-route")
        current = latest_turn(conn) if has_turn_schema(conn) else None
        if current is None or current.inbox_id != inbox_id:
            raise HostTurnNotFoundError("host turn has no matching claim")
        require_claim_receipt(conn, agent, current)
        if current.status is not HostTurnStatus.RECONCILIATION_REQUIRED:
            raise LookupError("turn is not awaiting reconciliation")
        terminal = replace(
            current, status=HostTurnStatus.FAILED, failure_reason=HostTurnFailure.INTERRUPTED
        )
        if dry_run:
            return terminal
        settled = finish_steered_group(
            conn,
            current,
            terminal,
            partial(turns.finish, agent=agent),
            settle_unconfirmed_interrupted=True,
        )
    turns.record_external_settlement(agent, settled)
    return settled
