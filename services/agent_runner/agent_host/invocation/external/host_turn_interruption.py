# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from functools import partial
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
from services.agent_runner.agent_host.invocation.host_turn import HostTurnNotFoundError
from services.agent_runner.agent_host.invocation.host_turn_store import (
    finish_steered_group,
    has_turn_schema,
    latest_completed,
    latest_turn,
    read_turn,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnRecord,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.settlement.commit import finish_turn


class AgyTurnInterruption(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    agent: UUID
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
    interruption: AgyTurnInterruption,
    verify_isolation: Callable[[AgyTurnInterruption], str],
) -> tuple[HostTurnRecord, bool]:
    if not writable:
        raise ValueError("Antigravity interruption requires the writable Host")
    current = _require_interruption_target(conn, interruption)
    has_writer = provider_writer_pending(conn)
    if has_writer and not holds_provider_writer(conn, writer=interruption.writer):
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
            interruption=interruption,
            verify_isolation=verify_isolation,
        )
        return current


def interrupt_unknown_agy_turn(
    writes: HostLocalWrites,
    interruption: AgyTurnInterruption,
    *,
    verify_isolation: Callable[[AgyTurnInterruption], str],
    handoff_id: int | None = None,
) -> HostTurnRecord:
    with writes.local_turn_transaction(
        interruption.agent,
        write=True,
        authorize=lambda trust, _: _require_operator(interruption, trust.cluster_id),
    ) as (conn, state):
        current, has_writer = _validate_interruption(
            conn,
            writable=state.writable,
            interruption=interruption,
            verify_isolation=verify_isolation,
        )
        terminal = finish_steered_group(
            conn,
            current,
            replace(
                current,
                status=HostTurnStatus.FAILED,
                failure_reason=HostTurnFailure.INTERRUPTED,
            ),
            partial(
                finish_turn,
                writes=writes,
                agent=interruption.agent,
                now=interruption.decided_at,
                handoff_id=handoff_id,
            ),
        )
        if has_writer:
            release_provider_writer(conn, writer=interruption.writer)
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
        or not _matches_turn(interruption, current)
        or has_native_admission(conn, current.inbox_id)
    ):
        raise ValueError("Antigravity interruption must match the latest unresolved turn")
    _require_chat_receipt(conn, interruption.agent, current)
    previous = latest_completed(conn)
    origin = read_turn(conn, interruption.writer_inbox_id)
    if (
        origin is None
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


def _matches_turn(interruption: AgyTurnInterruption, turn: HostTurnRecord) -> bool:
    return turn.status is HostTurnStatus.RECONCILIATION_REQUIRED and (
        interruption.inbox_id,
        interruption.operation_id,
        interruption.receipt_digest,
    ) == (turn.inbox_id, turn.inbox_operation_id, turn.receipt_digest)


def _require_chat_receipt(conn: Connection, agent: UUID, turn: HostTurnRecord) -> None:
    result = conn.execute(
        """
        SELECT receipt.principal, receipt.operation_key, receipt.digest
        FROM host_inbox_receipts AS receipt JOIN host_inbox AS inbox ON inbox.id = receipt.inbox_id
        WHERE receipt.inbox_id = ? AND receipt.inbox_operation_id = ?
          AND inbox.inbox_operation_id = receipt.inbox_operation_id
          AND inbox.principal = receipt.principal AND inbox.kind = 'chat'
        """,
        (turn.inbox_id, turn.inbox_operation_id),
    )
    match object_of(result.fetchone):
        case (str() as principal, str() as key, str() as digest):
            if (
                digest == turn.receipt_digest
                and inbox_operation_id(agent, OriginPrincipal(principal), OperationKey(key))
                == turn.inbox_operation_id
            ):
                return
        case _:
            pass
    raise ValueError("Antigravity interruption receipt does not match the committed inbox")


def agy_isolation_digest(
    agent: UUID, writer: UUID, writer_inbox_id: int, inbox_id: int, operation_id: str
) -> str:
    payload = f"{agent}:{writer}:{writer_inbox_id}:{inbox_id}:{operation_id}"
    return sha256(payload.encode()).hexdigest()


def prepare_agy_interruption(
    writes: HostLocalWrites,
    agent: UUID,
    inbox_id: int,
    *,
    operator: str,
    decided_at: datetime,
    session_id: str | None,
) -> tuple[AgyTurnInterruption, str]:
    """Build a verified interruption request from the agent's local turn journal."""
    with writes.local_turn_transaction(agent, write=False) as (conn, _state):
        turn = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
        if turn is None:
            raise HostTurnNotFoundError("turn has not been claimed")
        current = latest_turn(conn)
        if (
            turn.status is not HostTurnStatus.RECONCILIATION_REQUIRED
            or current is None
            or current.inbox_id != inbox_id
        ):
            raise LookupError("turn is not awaiting reconciliation")
        previous = latest_completed(conn)
        resolved_session = _resolved_agy_session(previous, session_id)
        writer, writer_inbox_id = _agy_writer_origin(conn, agent, current, previous)
    digest = agy_isolation_digest(
        agent,
        writer,
        writer_inbox_id,
        current.inbox_id,
        current.inbox_operation_id,
    )
    return (
        AgyTurnInterruption(
            agent=agent,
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
        origin = _find_writer_turn(conn, agent, writer, current, previous)
        return writer, origin.inbox_id
    origin = (
        previous
        if (
            previous is not None
            and previous.result is not None
            and previous.result.harness == Harness.ANTIGRAVITY.value
        )
        else current
    )
    return uuid5(agent, origin.inbox_operation_id), origin.inbox_id


def _find_writer_turn(
    conn: Connection,
    agent: UUID,
    writer: UUID,
    current: HostTurnRecord,
    previous: HostTurnRecord | None,
) -> HostTurnRecord:
    for candidate in (current, previous):
        if candidate is not None and uuid5(agent, candidate.inbox_operation_id) == writer:
            return candidate
    rows = object_sequence(
        conn.execute("SELECT inbox_id FROM host_turns ORDER BY inbox_id DESC").fetchall()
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
