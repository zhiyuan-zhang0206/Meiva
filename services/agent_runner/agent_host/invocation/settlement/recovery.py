# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
"""Three-way causal settlement for a turn that did not complete normally.

- Path A, a planned stop: an operator interrupt, a quiesce or deploy SIGTERM. Once the writer is
  isolated the turn settles `FAILED(INTERRUPTED)` and the inbox moves on. The input is never
  replayed; a shutdown interruption queues one system note for the next turn instead.
- Path B, an unexpected end: a provider crash, an unconfirmed stop or a daemon restart. Once the
  writer is isolated the turn settles from the provider record: `COMPLETED` when the record holds
  its terminal result, `FAILED(INTERRUPTED)` otherwise.
- Path C, our own parser or contract error: our failure never blocks the Agent (decision
  2026-12-18, rule 4). The turn settles `FAILED(INTERRUPTED)` with a loud alert and the inbox moves
  on; the provider's own record keeps what happened. Only a writer that survives isolation is
  quarantined as `RECONCILIATION_REQUIRED(EXECUTION_UNCERTAIN)`: two writers on one session is the
  one state that waits for an operator.
"""

from __future__ import annotations

import json
from dataclasses import replace
from sqlite3 import Connection
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from base.agents.inbox import sqlite_store
from base.agents.inbox.host_write import (
    DeliveryReceipt,
    InboundRequest,
    Insert,
    OperationKey,
    OriginPrincipal,
)
from base.agents.inbox.host_write import decide_inbound as _decide_inbound
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.system_note import wrap_system_note
from base.log import logger
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_METADATA,
    CheckpointSeal,
    RowDisposition,
)
from services.agent_runner.agent_host.invocation.host_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.host_turn_claims import uncertain_turn
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)

RESTART_NOTE_PRINCIPAL = OriginPrincipal("system")
_RESTART_NOTE_KEY = "host-restart-interrupted:"
# meiva:note
# A note turn a later restart interrupts gets a note of its own (the agent was resuming work and
# would otherwise sit idle with it unfinished), up to this many notes in a row for one interrupted
# input. Each note needs another restart to interrupt it, so the bound only stops a host that
# restarts on every turn from feeding the agent notes forever.
MAX_RESTART_NOTES_IN_A_ROW = 3
_METADATA = TypeAdapter(dict[str, object])


def interrupted(running: HostTurnRecord) -> HostTurnRecord:
    """The Path A and Path B terminal for a turn whose writer is isolated and has no result."""
    return replace(
        running, status=HostTurnStatus.FAILED, failure_reason=HostTurnFailure.INTERRUPTED
    )


def unreadable(agent: UUID, running: HostTurnRecord, cause: str) -> HostTurnRecord:
    """The Path C terminal: a loud alert, and the turn settles interrupted so the inbox moves on."""
    logger.error(
        "[{label}] {body}",
        label="turn",
        event="turn_unreadable",
        body=(
            f"ALERT: Agent {agent} turn inbox #{running.inbox_id} settled interrupted because the "
            f"host could not read its outcome ({cause}); the provider record keeps what happened"
        ),
        agent_id=str(agent),
        inbox_id=running.inbox_id,
        generation=running.generation,
        cause=cause,
    )
    return interrupted(running)


def quarantine(agent: UUID, running: HostTurnRecord, cause: str) -> HostTurnRecord:
    """Park only this Agent's new turns while an old writer may still run, with a loud alert."""
    logger.error(
        "[{label}] {body}",
        label="turn",
        event="turn_quarantined",
        body=(
            f"ALERT: Agent {agent} turn inbox #{running.inbox_id} is quarantined ({cause}); "
            "its new turns wait until an operator reconciles or settles it"
        ),
        agent_id=str(agent),
        inbox_id=running.inbox_id,
        generation=running.generation,
        cause=cause,
    )
    return uncertain_turn(running)


def restart_note_text(inbox_id: int, *, resuming: bool = False) -> str:
    earlier = (
        " That input was itself the note of an earlier restart, so the work it resumed is not"
        " finished."
        if resuming
        else ""
    )
    return wrap_system_note(
        f"The host stopped (a deploy or a planned restart) while you were working on inbox "
        f"#{inbox_id}. That turn was interrupted and its input will not be replayed.{earlier} "
        "Running tools and shell sessions may not have survived. Check the state of what you were "
        "doing and decide how to continue."
    )


def stage_restart_note(conn: Connection, agent: UUID, settled: HostTurnRecord) -> None:
    """Queue the one system note that tells the Agent a shutdown interrupted its turn."""
    if settled.failure_reason is not HostTurnFailure.INTERRUPTED or has_native_admission(
        conn, settled.inbox_id
    ):
        return
    interrupted_input = sqlite_store.read_inbound_fact(conn, agent, settled.inbox_id)
    if interrupted_input is None:
        return
    notes, root = _note_chain(interrupted_input.receipt, settled.inbox_operation_id)
    if notes >= MAX_RESTART_NOTES_IN_A_ROW:
        return
    request = InboundRequest(
        agent=agent,
        routed_generation=settled.generation,
        principal=RESTART_NOTE_PRINCIPAL,
        operation_key=OperationKey(_RESTART_NOTE_KEY * (notes + 1) + root),
        kind="chat",
        content=restart_note_text(settled.inbox_id, resuming=notes > 0),
    )
    receipt = sqlite_store.read_receipt(conn, agent, request.principal, request.operation_key)
    decision = _decide_inbound(receipt, request, host_generation=settled.generation)
    if isinstance(decision, Insert):
        _ = sqlite_store.insert_inbound(
            conn, request, generation=settled.generation, digest=decision.digest
        )


def _note_chain(interrupted: DeliveryReceipt, operation_id: str) -> tuple[int, str]:
    """How many restart notes in a row end with the interrupted input, and the input they began from.

    A note's key is one prefix per note in the chain before the operation id of the input the first
    note was about, so any other input is a chain of none that begins from itself.
    """
    key = interrupted.operation_key.value
    if interrupted.principal != RESTART_NOTE_PRINCIPAL or not key.startswith(_RESTART_NOTE_KEY):
        return 0, operation_id
    count = 0
    while key.startswith(_RESTART_NOTE_KEY):
        key, count = key.removeprefix(_RESTART_NOTE_KEY), count + 1
    return count, key


def native_admission_seal(conn: Connection, inbox_id: int) -> HostTurnResult | None:
    """The committed final Native checkpoint that consumed this admission, if one exists.

    A final seal commits its turn in the same transaction, so a running admission normally has
    none; reading it keeps startup recovery from interrupting a turn the record completed. The
    backfilled result carries no reply reference: the reply stays in the checkpoint history.
    """
    admission = object_of(
        conn.execute(
            "SELECT agent_id, lease_id, turn FROM host_native_admissions WHERE inbox_id = ?",
            (inbox_id,),
        ).fetchone
    )
    has_checkpoints = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'native_checkpoints'"
        ).fetchone
    ) == (1,)
    match admission:
        case (int() as agent_id, str() as lease_id, int() as turn) if has_checkpoints:
            thread = str(agent_id)
        case _:
            return None
    rows = object_sequence(
        conn.execute(
            "SELECT checkpoint_id, metadata FROM native_checkpoints "
            "WHERE thread_id = ? AND checkpoint_ns = '' ORDER BY checkpoint_id DESC",
            (thread,),
        ).fetchall()
    )
    for row in rows:
        match row:
            case (str() as checkpoint_id, str() as metadata):
                pass
            case _:
                raise ValueError("Invalid Native checkpoint row")
        if _final_seal(metadata, lease_id, turn, inbox_id) is not None:
            ref = json.dumps(
                {"checkpoint_id": checkpoint_id, "inbox_id": inbox_id}, separators=(",", ":")
            )
            return HostTurnResult(
                harness="meiva",
                session_id=thread,
                provider_turn_id=str(turn),
                evidence_ref=ref,
            )
    return None


def _final_seal(metadata: str, lease_id: str, turn: int, inbox_id: int) -> CheckpointSeal | None:
    if NATIVE_CHECKPOINT_METADATA not in metadata:
        return None
    try:
        fields = _METADATA.validate_json(metadata)
        seal = CheckpointSeal.model_validate(fields.get(NATIVE_CHECKPOINT_METADATA))
    except (ValidationError, ValueError):
        return None
    if (
        seal.final
        and seal.lease_id.hex == lease_id
        and seal.turn == turn
        and any(
            row.attempt.row_id == inbox_id and row.disposition is RowDisposition.CONSUME
            for row in seal.verdicts
        )
    ):
        return seal
    return None
