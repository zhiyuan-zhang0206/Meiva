# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
"""Three-way causal settlement for a turn that did not complete normally.

- Path A, a planned stop: an operator interrupt, a quiesce or deploy SIGTERM. Once the writer is
  isolated the turn settles `FAILED(INTERRUPTED)` and the inbox moves on. The input is never
  replayed; a shutdown interruption queues one System Note (`stage_stop_note`) instead.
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

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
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
    request_digest,
)
from base.agents.inbox.host_write import decide_inbound as _decide_inbound
from base.agents.messages.envelope import sender_class
from base.agents.messages.reply_intent import REPLY_VISIBILITY_RESEND
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.system_note import wrap_system_note
from base.log import logger
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_METADATA,
    CheckpointSeal,
    RowDisposition,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.host_turn_claims import uncertain_turn
from services.agent_runner.agent_host.invocation.host_turn_store import (
    release_steered_turn,
    steered_foreground,
    steered_turns,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    CHAT_INBOUND_KINDS,
    HARNESS_HANDOFF_KIND,
    QUOTA_RETRY_KIND,
    QUOTA_RETRY_PREFIX,
    HostTurnFailure,
    HostTurnInput,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
    inbound_source,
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


def not_submitted(running: HostTurnRecord, error: Exception) -> HostTurnRecord:
    """The terminal for a refusal before submit; the refusal's message is the operator's detail."""
    logger.warning("Turn {} was not submitted: {}", running.inbox_operation_id, error)
    return replace(
        running,
        status=HostTurnStatus.FAILED,
        failure_reason=HostTurnFailure.NOT_SUBMITTED,
        failure_detail=str(error) or None,
    )


def interrupted(running: HostTurnRecord) -> HostTurnRecord:
    """The Path A and Path B terminal for a turn whose writer is isolated and has no result."""
    return replace(
        running, status=HostTurnStatus.FAILED, failure_reason=HostTurnFailure.INTERRUPTED
    )


def startup_terminal(
    agent: UUID, current: HostTurnRecord, *, isolated: bool, proven: HostTurnResult | None
) -> HostTurnRecord:
    if not isolated:
        return quarantine(agent, current, "old provider writer survived the restart")
    if proven is not None:
        return replace(current, status=HostTurnStatus.COMPLETED, result=proven, failure_reason=None)
    return interrupted(current)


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
        cause=cause,
    )
    return uncertain_turn(running)


def stop_note_text(*, interrupted: int | None, resuming: bool, lost: tuple[str, ...]) -> str:
    """The one System Note of a host stop: what it interrupted and which background work it ended."""
    parts = [
        "The host stopped your work (a deploy, a planned restart, or the host closing your CLI)."
    ]
    if interrupted is not None:
        parts.append(
            f"You were working on inbox #{interrupted}. That turn was interrupted and its input "
            "will not be replayed."
        )
        if resuming:
            parts.append(
                "That input was itself the note of an earlier restart, so the work it resumed is "
                "not finished."
            )
    if lost:
        listed = "\n".join(f"- {item}" for item in lost)
        parts.append(
            "Background work that was still running stopped, and nothing will report back from "
            f"it:\n\n{listed}\n"
        )
    else:
        parts.append("Running tools and shell sessions may not have survived.")
    parts.append(
        "Check the state of what you were doing, tell the user if it matters, and decide how to "
        "continue."
    )
    return wrap_system_note(" ".join(parts))


def stage_reply_correction(
    conn: Connection, writes: HostLocalWrites, agent: UUID, settled: HostTurnRecord
) -> None:
    inbound = sqlite_store.read_inbound_fact(conn, agent, settled.inbox_id)
    if inbound is None or sender_class(inbound_source(inbound)) != "user":
        return
    result = settled.result
    if result is None:
        return
    delivery_key = result.input_keys[-1] if result.input_keys else settled.inbox_operation_id
    if settled.inbox_operation_id != delivery_key:
        return
    _ = writes.stage_inbound(
        conn,
        InboundRequest(
            agent=agent,
            principal=RESTART_NOTE_PRINCIPAL,
            operation_key=OperationKey(f"reply-visibility:{delivery_key}"),
            kind="chat",
            content=REPLY_VISIBILITY_RESEND,
        ),
        target=agent,
    )


# meiva:note
# The one notice mechanism of a host stop (decision 2026-12-18, rule 5): a stop that interrupted a
# turn, ended background work, or both, queues one System Note. A note about an interrupted input
# is keyed by that input's chain, so the note turn a later stop interrupts gets the next note, up
# to `MAX_RESTART_NOTES_IN_A_ROW`. A stop that interrupted no turn is keyed by `key` (the caller's
# identity for that stop), so a repeated close of the same work queues it once.
def stage_stop_note(
    conn: Connection,
    agent: UUID,
    *,
    interrupted: HostTurnRecord | None,
    lost: tuple[str, ...],
    key: str | None = None,
) -> None:
    """Queue the one System Note that tells the Agent what a host stop ended."""
    notes, operation = 0, key
    if interrupted is not None:
        fact = sqlite_store.read_inbound_fact(conn, agent, interrupted.inbox_id)
        if fact is None:
            return
        notes, root = _note_chain(fact.receipt, interrupted.inbox_operation_id)
        if notes >= MAX_RESTART_NOTES_IN_A_ROW:
            return
        operation = _RESTART_NOTE_KEY * (notes + 1) + root
    if operation is None or (interrupted is None and not lost):
        return
    request = InboundRequest(
        agent=agent,
        principal=RESTART_NOTE_PRINCIPAL,
        operation_key=OperationKey(operation),
        kind="chat",
        content=stop_note_text(
            interrupted=None if interrupted is None else interrupted.inbox_id,
            resuming=notes > 0,
            lost=lost,
        ),
    )
    receipt = sqlite_store.read_receipt(conn, agent, request.principal, request.operation_key)
    decision = _decide_inbound(receipt, request)
    if isinstance(decision, Insert):
        _ = sqlite_store.insert_inbound(conn, request, digest=decision.digest)


def stage_quota_retry(conn: Connection, agent: UUID, root: HostTurnRecord) -> None:
    """Give a failed input a new provider key and keep its original attempt on the timeline."""
    for turn in (root, *steered_turns(conn, root.inbox_id)):
        if turn.status is not HostTurnStatus.FAILED or turn.cancel_requested:
            continue
        fact = sqlite_store.read_inbound_fact(conn, agent, turn.inbox_id)
        if fact is None:
            raise ValueError("Quota replay requires the accepted inbox receipt")
        if fact.kind not in CHAT_INBOUND_KINDS or fact.kind == HARNESS_HANDOFF_KIND:
            continue
        original = (
            fact.receipt.operation_key.value.removeprefix(QUOTA_RETRY_PREFIX).split(":")[0]
            if fact.kind == QUOTA_RETRY_KIND
            else str(turn.inbox_id)
        )
        request = InboundRequest(
            agent,
            fact.receipt.principal,
            OperationKey(f"{QUOTA_RETRY_PREFIX}{original}:{turn.inbox_operation_id}"),
            QUOTA_RETRY_KIND,
            fact.content,
            fact.payload_json,
        )
        _ = sqlite_store.insert_inbound(conn, request, digest=request_digest(request))


def note_turn_stop(
    conn: Connection,
    agent: UUID,
    settled: HostTurnRecord,
    *,
    shutdown: bool,
    lost: tuple[str, ...],
) -> None:
    """The stop note of a settled turn: its interruption by a shutdown, or the work a stop ended."""
    if (
        shutdown
        and settled.failure_reason is HostTurnFailure.INTERRUPTED
        and not has_native_admission(conn, settled.inbox_id)
    ):
        stage_stop_note(conn, agent, interrupted=settled, lost=lost)
    else:
        key = f"host-turn-stopped:{settled.inbox_operation_id}"
        stage_stop_note(conn, agent, interrupted=None, lost=lost, key=key)


# meiva:note
# Redelivery after the CLI is gone (decision 2026-12-18, rule 3): an input steered into a turn whose
# CLI process is now gone was consumed only if the record shows it, as a user row or a merged
# `queued_command`. One the record lacks never reached the model (the CLI loses its unconsumed queue
# when it dies), so its reservation is released and admission delivers it again in inbox order. One
# the record shows settles with its turn and is never sent twice. `consumed` returns None when the
# record cannot be read; the inputs then settle with their turn, as before.
type ConsumedInputs = Callable[
    [UUID, HostTurnResult | None, tuple[str, ...]], frozenset[str] | None
]


async def release_unconsumed(
    writes: HostLocalWrites,
    root: HostTurnRecord,
    turn_input: HostTurnInput,
    consumed: ConsumedInputs | None,
) -> None:
    """Release the steered inputs of a turn whose CLI is gone that its record shows unconsumed."""
    if consumed is None:
        return
    agent = turn_input.inbound.receipt.agent
    _ = await asyncio.to_thread(
        _release_unconsumed, writes, agent, root, partial(consumed, agent, turn_input.previous)
    )


def _release_unconsumed(
    writes: HostLocalWrites,
    agent: UUID,
    root: HostTurnRecord,
    consumed: Callable[[tuple[str, ...]], frozenset[str] | None],
) -> tuple[int, ...]:
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        pending = tuple(
            turn
            for turn in steered_turns(conn, root.inbox_id)
            if turn.status is HostTurnStatus.RUNNING
            and (binding := steered_foreground(conn, turn.inbox_id)) is not None
            and not binding[1]
        )
    if not pending:
        return ()
    seen = consumed(tuple(turn.inbox_operation_id for turn in pending))
    if seen is None:
        return ()
    unseen = tuple(turn for turn in pending if turn.inbox_operation_id not in seen)
    if not unseen:
        return ()
    with writes.local_turn_transaction(agent, write=True) as (conn, _):
        for turn in unseen:
            release_steered_turn(conn, turn)
    logger.info(
        "Released {} steered input(s) of inbox #{} the record shows unconsumed",
        len(unseen),
        root.inbox_id,
    )
    return tuple(turn.inbox_id for turn in unseen)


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
