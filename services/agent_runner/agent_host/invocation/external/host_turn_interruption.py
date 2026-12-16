# meiva:link services/agent_runner/agent_host/lifecycle/docs/owner-local.md

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection
from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from base.agents.inbox.host_write import OperationKey, OriginPrincipal, inbox_operation_id
from base.agents.runtime_events.host_provider_writer import (
    holds_provider_writer,
    provider_writer_pending,
    release_provider_writer,
)
from base.api_contracts.agent_contract import Harness
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnGenerationMismatchError,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    finish_steered_group,
    has_turn_schema,
    latest_completed,
    latest_turn,
    read_turn,
    settle_turn,
    upgrade_turn_schema_for_interruption,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnRecord,
    HostTurnStatus,
)


class AgyTurnInterruption(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    agent: UUID
    generation: int = Field(ge=0)
    writer: UUID
    writer_inbox_id: int = Field(gt=0)
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
    inbox_id: int = Field(gt=0)
    operation_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    receipt_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    operator: str = Field(pattern=r"^operator:\S+$", max_length=256)
    decision: Literal["interrupt_without_replay"]
    decided_at: AwareDatetime
    isolation_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def _validate_interruption(
    conn: Connection,
    *,
    writable: bool,
    placement_generation: int,
    interruption: AgyTurnInterruption,
    verify_isolation: Callable[[AgyTurnInterruption], str],
) -> tuple[HostTurnRecord, bool]:
    if not writable or placement_generation != interruption.generation:
        raise ValueError("Antigravity interruption requires the current writable Owner generation")
    current = _require_interruption_target(conn, interruption)
    if (
        _has_table(conn, "host_agy_background_uncertain")
        and conn.execute("SELECT 1 FROM host_agy_background_uncertain LIMIT 1").fetchone()
        is not None
    ):
        raise ValueError("Antigravity has unconfirmed background work")
    has_writer = provider_writer_pending(conn)
    if has_writer and not holds_provider_writer(
        conn, writer=interruption.writer, generation=interruption.generation
    ):
        raise ValueError("Antigravity interruption requires the exact reserved writer")
    if verify_isolation(interruption) != interruption.isolation_sha256:
        raise ValueError("Antigravity writer isolation evidence does not match")
    return current, has_writer


def dry_run_unknown_agy_turn(
    writes: HostLocalWrites,
    interruption: AgyTurnInterruption,
    *,
    verify_isolation: Callable[[AgyTurnInterruption], str],
) -> HostTurnRecord:
    """Validate an Antigravity turn interruption without mutating agent state."""
    with writes.local_turn_transaction(
        interruption.agent,
        write=False,
        authorize=lambda trust, _: _require_operator(interruption, trust.cluster_id),
    ) as (conn, state):
        current, _ = _validate_interruption(
            conn,
            writable=state.writable,
            placement_generation=state.placement.generation,
            interruption=interruption,
            verify_isolation=verify_isolation,
        )
        return current


def interrupt_unknown_agy_turn(
    writes: HostLocalWrites,
    interruption: AgyTurnInterruption,
    *,
    verify_isolation: Callable[[AgyTurnInterruption], str],
) -> HostTurnRecord:
    with writes.local_turn_transaction(
        interruption.agent,
        write=True,
        authorize=lambda trust, _: _require_operator(interruption, trust.cluster_id),
    ) as (conn, state):
        current, has_writer = _validate_interruption(
            conn,
            writable=state.writable,
            placement_generation=state.placement.generation,
            interruption=interruption,
            verify_isolation=verify_isolation,
        )
        upgrade_turn_schema_for_interruption(conn)
        terminal = finish_steered_group(
            conn,
            current,
            replace(
                current,
                status=HostTurnStatus.FAILED,
                failure_reason=HostTurnFailure.INTERRUPTED,
            ),
            settle_turn,
        )
        if has_writer:
            release_provider_writer(
                conn, writer=interruption.writer, generation=interruption.generation
            )
        return terminal


def _require_operator(interruption: AgyTurnInterruption, cluster: str) -> None:
    if interruption.operator != f"operator:{cluster}":
        raise ValueError("Antigravity interruption requires this cluster's operator")


def _require_writer_session_continuity(
    conn: Connection,
    interruption: AgyTurnInterruption,
    current: HostTurnRecord,
    origin: HostTurnRecord,
    previous: HostTurnRecord | None,
) -> None:
    if origin == current:
        if previous is not None:
            if not _same_session(previous, interruption.session_id):
                raise ValueError(
                    "Antigravity interruption does not match the writer and confirmed session"
                )
            _require_chat_receipt(conn, interruption.agent, previous)
        return
    if (
        previous is None
        or origin.inbox_id > previous.inbox_id
        or not _same_session(origin, interruption.session_id)
        or not _same_session(previous, interruption.session_id)
    ):
        raise ValueError("Antigravity interruption does not match the writer and confirmed session")
    if previous != origin:
        _require_chat_receipt(conn, interruption.agent, previous)


def _require_interruption_target(
    conn: Connection, interruption: AgyTurnInterruption
) -> HostTurnRecord:
    current = latest_turn(conn) if has_turn_schema(conn) else None
    if (
        current is None
        or not _matches_turn(interruption, interruption.agent, interruption.generation, current)
        or has_native_admission(conn, current.inbox_id)
    ):
        raise ValueError("Antigravity interruption must match the latest unresolved turn")
    _require_chat_receipt(conn, interruption.agent, current)
    previous = latest_completed(conn)
    origin = read_turn(conn, interruption.writer_inbox_id)
    if (
        origin is None
        or origin.generation != interruption.generation
        or uuid5(interruption.agent, origin.inbox_operation_id) != interruption.writer
    ):
        raise ValueError("Antigravity interruption does not match the writer and confirmed session")
    _require_chat_receipt(conn, interruption.agent, origin)
    _require_writer_session_continuity(conn, interruption, current, origin, previous)
    return current


def _same_session(turn: HostTurnRecord, session_id: str) -> bool:
    return (
        turn.status is HostTurnStatus.COMPLETED
        and turn.result is not None
        and (turn.result.harness, turn.result.session_id) == (Harness.ANTIGRAVITY.value, session_id)
    )


def _matches_turn(
    interruption: AgyTurnInterruption, agent: UUID, generation: int, turn: HostTurnRecord
) -> bool:
    return (
        turn.status is HostTurnStatus.RECONCILIATION_REQUIRED
        and (interruption.agent, interruption.generation) == (agent, generation)
        and (
            interruption.inbox_id,
            interruption.operation_id,
            interruption.receipt_digest,
            interruption.generation,
        )
        == (turn.inbox_id, turn.inbox_operation_id, turn.receipt_digest, turn.generation)
    )


def _require_chat_receipt(conn: Connection, agent: UUID, turn: HostTurnRecord) -> None:
    result = conn.execute(
        """
        SELECT receipt.principal, receipt.operation_key, receipt.generation, receipt.digest
        FROM host_inbox_receipts AS receipt JOIN host_inbox AS inbox ON inbox.id = receipt.inbox_id
        WHERE receipt.inbox_id = ? AND receipt.inbox_operation_id = ?
          AND inbox.inbox_operation_id = receipt.inbox_operation_id
          AND inbox.principal = receipt.principal AND inbox.kind = 'chat'
        """,
        (turn.inbox_id, turn.inbox_operation_id),
    )
    match object_of(result.fetchone):
        case (str() as principal, str() as key, int() as generation, str() as digest):
            if (
                generation <= turn.generation
                and digest == turn.receipt_digest
                and inbox_operation_id(agent, OriginPrincipal(principal), OperationKey(key))
                == turn.inbox_operation_id
            ):
                return
        case _:
            pass
    raise ValueError("Antigravity interruption receipt does not match the committed inbox")


def _has_table(conn: Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def agy_isolation_digest(
    agent: UUID,
    generation: int,
    writer: UUID,
    writer_inbox_id: int,
    inbox_id: int,
    operation_id: str,
) -> str:
    payload = f"{agent}:{generation}:{writer}:{writer_inbox_id}:{inbox_id}:{operation_id}"
    return sha256(payload.encode()).hexdigest()


def prepare_agy_interruption(
    writes: HostLocalWrites,
    agent: UUID,
    inbox_id: int,
    *,
    generation: int,
    operator: str,
    decided_at: datetime,
    session_id: str | None,
) -> tuple[AgyTurnInterruption, str]:
    """Build a verified interruption request from the agent's local turn journal."""
    with writes.local_turn_transaction(agent, write=False) as (conn, _state):
        turn = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
        if turn is None:
            raise HostTurnNotFoundError("turn has not been claimed")
        if turn.generation != generation:
            raise HostTurnGenerationMismatchError("turn placement generation has changed")
        current = latest_turn(conn)
        if (
            turn.status is not HostTurnStatus.RECONCILIATION_REQUIRED
            or current is None
            or current.inbox_id != inbox_id
        ):
            raise LookupError("turn is not awaiting reconciliation")
        previous = latest_completed(conn)
        resolved_session = _resolved_agy_session(previous, session_id)
        writer, writer_inbox_id = _agy_writer_origin(conn, agent, generation, current, previous)
    digest = agy_isolation_digest(
        agent,
        generation,
        writer,
        writer_inbox_id,
        current.inbox_id,
        current.inbox_operation_id,
    )
    return (
        AgyTurnInterruption(
            agent=agent,
            generation=generation,
            writer=writer,
            writer_inbox_id=writer_inbox_id,
            session_id=resolved_session,
            inbox_id=current.inbox_id,
            operation_id=current.inbox_operation_id,
            receipt_digest=current.receipt_digest,
            operator=operator,
            decision="interrupt_without_replay",
            decided_at=decided_at,
            isolation_sha256=digest,
        ),
        resolved_session,
    )


def _resolved_agy_session(previous: HostTurnRecord | None, session_id: str | None) -> str:
    if session_id is not None:
        return session_id
    if (
        previous is not None
        and previous.result is not None
        and previous.result.harness == Harness.ANTIGRAVITY.value
    ):
        return previous.result.session_id
    return "unconfirmed"


def _agy_writer_origin(
    conn: Connection,
    agent: UUID,
    generation: int,
    current: HostTurnRecord,
    previous: HostTurnRecord | None,
) -> tuple[UUID, int]:
    if provider_writer_pending(conn):
        row = object_of(
            conn.execute("SELECT writer FROM host_provider_writer WHERE singleton = 1").fetchone
        )
        match row:
            case (str() as raw_writer,):
                writer = UUID(raw_writer)
            case _:
                raise ValueError("Invalid Antigravity provider writer row")
        origin = _find_writer_turn(conn, agent, generation, writer, current, previous)
        return writer, origin.inbox_id
    origin = (
        previous
        if (
            previous is not None
            and previous.generation == generation
            and previous.result is not None
            and previous.result.harness == Harness.ANTIGRAVITY.value
        )
        else current
    )
    return uuid5(agent, origin.inbox_operation_id), origin.inbox_id


def _find_writer_turn(
    conn: Connection,
    agent: UUID,
    generation: int,
    writer: UUID,
    current: HostTurnRecord,
    previous: HostTurnRecord | None,
) -> HostTurnRecord:
    for candidate in (current, previous):
        if (
            candidate is not None
            and candidate.generation == generation
            and uuid5(agent, candidate.inbox_operation_id) == writer
        ):
            return candidate
    rows = object_sequence(
        conn.execute(
            "SELECT inbox_id FROM host_turns WHERE generation = ? ORDER BY inbox_id DESC",
            (generation,),
        ).fetchall()
    )
    for row in rows:
        match row:
            case (int() as candidate_id,):
                candidate = read_turn(conn, candidate_id)
                if candidate is not None and uuid5(agent, candidate.inbox_operation_id) == writer:
                    return candidate
            case _:
                continue
    raise ValueError("Antigravity writer has no matching turn")
