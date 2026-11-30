# meiva:link gateway/agents/docs/agent-transfer.md

from collections.abc import Generator
from contextlib import contextmanager
from typing import Literal

import psycopg

from base.db.transaction import ConnectionSource, write_transaction
from ops.agent_transfer.errors import (
    WorkspaceTransferBundleRequiredError,
    WorkspaceTransferConflictError,
)
from ops.agent_transfer.results import (
    Placement,
    TransferResult,
    lock_placement,
    require_no_claim,
    require_result,
    require_transfer_schema,
)

type TransferAction = Literal[
    "seal",
    "export",
    "prepare",
    "stage",
    "promote",
    "ready",
    "launch",
    "abort",
    "finalize_source",
    "finalize_target",
]

_SOURCE_ACTIONS = {"seal", "export", "finalize_source"}
_PRECOMMIT_ACTIONS = {"seal", "export", "prepare", "stage"}


def _verify_before_cutover(
    ticket: TransferResult,
    placement: Placement,
    action: TransferAction,
    generation: str | None,
) -> None:
    state = "ABORTED" if action == "abort" else "PREPARED"
    if ticket.state != state or not ticket.on_source(placement):
        raise WorkspaceTransferConflictError(
            "Transfer action requires the original source placement"
        )
    if action in _SOURCE_ACTIONS:
        return
    if ticket.target_prepared and generation != ticket.expected_target_generation:
        raise WorkspaceTransferConflictError("Target workspace generation changed")
    if action in {"stage", "abort"} and not ticket.target_prepared:
        raise WorkspaceTransferConflictError("Target was not prepared for this transfer")


def _verify_after_cutover(
    ticket: TransferResult,
    placement: Placement,
    action: TransferAction,
    generation: str | None,
) -> None:
    if ticket.state != "COMMITTED" or not ticket.on_target(placement):
        raise WorkspaceTransferConflictError(
            "Transfer action requires the current committed placement"
        )
    if action == "promote":
        if generation not in {ticket.expected_target_generation, ticket.transfer_id}:
            raise WorkspaceTransferConflictError("Target workspace generation changed")
    elif action not in _SOURCE_ACTIONS and generation != ticket.transfer_id:
        raise WorkspaceTransferConflictError("Target workspace generation is not promoted")
    if action in {"launch", "finalize_source", "finalize_target"} and not ticket.ready:
        raise WorkspaceTransferConflictError("Target workspace is not ready")
    if action.startswith("finalize") and not ticket.launched:
        raise WorkspaceTransferConflictError("Target launch intent has not committed")


def _verify_action(
    ticket: TransferResult,
    placement: Placement,
    action: TransferAction,
    machine: str,
    generation: str | None,
) -> None:
    source = action in _SOURCE_ACTIONS
    if machine != (ticket.from_machine if source else ticket.to_machine):
        raise WorkspaceTransferConflictError("Transfer action addressed to the wrong machine")
    if source and generation != ticket.source_generation:
        raise WorkspaceTransferConflictError("Source workspace generation changed")
    if action in _PRECOMMIT_ACTIONS or action == "abort":
        _verify_before_cutover(ticket, placement, action, generation)
    else:
        _verify_after_cutover(ticket, placement, action, generation)


def _acquire(
    conn: psycopg.Connection,
    *,
    agent_id: int,
    transfer_id: str,
    action: TransferAction,
    machine: str,
    generation: str | None,
) -> tuple[TransferResult, bool]:
    require_transfer_schema(conn)
    placement = lock_placement(conn, agent_id)
    ticket = require_result(conn, transfer_id, agent_id)
    _verify_action(ticket, placement, action, machine, generation)
    if (
        ticket.state != "PREPARED"
        and conn.execute(
            "SELECT 1 FROM runtime_transfer_results WHERE agent_id = %s AND state = 'PREPARED'",
            (agent_id,),
        ).fetchone()
        is not None
    ):
        raise WorkspaceTransferConflictError("A newer transfer has reserved this agent")
    if action == "export" and ticket.action == "stage":
        if (
            not ticket.sealed
            or not ticket.target_prepared
            or ticket.source_digest is None
            or ticket.source_cut != placement.session_index
            or ticket.action_generation != ticket.expected_target_generation
        ):
            raise WorkspaceTransferConflictError("Stage has no matching immutable source export")
        return ticket, False
    if ticket.action == action:
        # meiva:link gateway/agents/docs/agent-transfer.md
        if ticket.action_generation != generation and not (
            action == "promote" and generation == transfer_id
        ):
            raise WorkspaceTransferConflictError("Claimed workspace generation changed")
    else:
        require_no_claim(conn, agent_id)
        conn.execute(
            "UPDATE runtime_transfer_results SET action = %s, action_generation = %s "
            "WHERE transfer_id = %s",
            (action, generation, transfer_id),
        )
    return ticket, True


@contextmanager
def action_claim(
    pool: ConnectionSource,
    *,
    agent_id: int,
    transfer_id: str,
    action: TransferAction,
    machine: str,
    generation: str | None,
) -> Generator[TransferResult]:
    # meiva:link gateway/agents/docs/agent-transfer.md
    with write_transaction(pool) as conn:
        ticket, owns_claim = _acquire(
            conn,
            agent_id=agent_id,
            transfer_id=transfer_id,
            action=action,
            machine=machine,
            generation=generation,
        )
    if not owns_claim:
        yield ticket
        return
    release_claim = action != "seal"
    try:
        yield ticket
    except WorkspaceTransferBundleRequiredError:
        release_claim = False
        raise
    else:
        release_claim = True
    finally:
        # meiva:link gateway/agents/docs/agent-transfer.md
        if release_claim:
            with write_transaction(pool) as conn:
                _ = lock_placement(conn, agent_id)
                _ = conn.execute(
                    "UPDATE runtime_transfer_results SET action = NULL, action_generation = NULL "
                    "WHERE transfer_id = %s AND action = %s",
                    (transfer_id, action),
                )
