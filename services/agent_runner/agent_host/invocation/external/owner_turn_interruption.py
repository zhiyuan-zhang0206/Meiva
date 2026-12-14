# meiva:link services/agent_runner/agent_host/lifecycle/docs/owner-local.md

from collections.abc import Callable
from dataclasses import replace
from sqlite3 import Connection
from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from base.agents.inbox.owner_write import OperationKey, OriginPrincipal, inbox_operation_id
from base.agents.runtime_events.owner_provider_writer import (
    holds_provider_writer,
    release_provider_writer,
)
from base.api_contracts.agent_contract import Harness
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    finish_steered_group,
    has_turn_schema,
    latest_completed,
    latest_turn,
    read_turn,
    settle_turn,
    upgrade_turn_schema_for_interruption,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnFailure,
    OwnerTurnRecord,
    OwnerTurnStatus,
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


def interrupt_unknown_agy_turn(
    writes: OwnerLocalWrites,
    interruption: AgyTurnInterruption,
    *,
    verify_isolation: Callable[[AgyTurnInterruption], str],
) -> OwnerTurnRecord:
    with writes.local_turn_transaction(
        interruption.agent,
        write=True,
        authorize=lambda trust, _: _require_operator(interruption, trust.cluster_id),
    ) as (conn, state):
        if not state.writable or state.placement.generation != interruption.generation:
            raise ValueError(
                "Antigravity interruption requires the current writable Owner generation"
            )
        current = _require_interruption_target(conn, interruption)
        if (
            _has_table(conn, "owner_agy_background_uncertain")
            and conn.execute("SELECT 1 FROM owner_agy_background_uncertain LIMIT 1").fetchone()
            is not None
        ):
            raise ValueError("Antigravity has unconfirmed background work")
        if not holds_provider_writer(
            conn, writer=interruption.writer, generation=interruption.generation
        ):
            raise ValueError("Antigravity interruption requires the exact reserved writer")
        if verify_isolation(interruption) != interruption.isolation_sha256:
            raise ValueError("Antigravity writer isolation evidence does not match")
        upgrade_turn_schema_for_interruption(conn)
        terminal = finish_steered_group(
            conn,
            current,
            replace(
                current,
                status=OwnerTurnStatus.FAILED,
                failure_reason=OwnerTurnFailure.INTERRUPTED,
            ),
            settle_turn,
        )
        release_provider_writer(
            conn, writer=interruption.writer, generation=interruption.generation
        )
        return terminal


def _require_operator(interruption: AgyTurnInterruption, cluster: str) -> None:
    if interruption.operator != f"operator:{cluster}":
        raise ValueError("Antigravity interruption requires this cluster's operator")


def _require_interruption_target(
    conn: Connection, interruption: AgyTurnInterruption
) -> OwnerTurnRecord:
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
        previous is None
        or origin is None
        or origin.inbox_id > previous.inbox_id
        or origin.generation != interruption.generation
        or uuid5(interruption.agent, origin.inbox_operation_id) != interruption.writer
        or not _same_session(origin, interruption.session_id)
        or not _same_session(previous, interruption.session_id)
    ):
        raise ValueError("Antigravity interruption does not match the writer and confirmed session")
    _require_chat_receipt(conn, interruption.agent, origin)
    if previous != origin:
        _require_chat_receipt(conn, interruption.agent, previous)
    return current


def _same_session(turn: OwnerTurnRecord, session_id: str) -> bool:
    return (
        turn.status is OwnerTurnStatus.COMPLETED
        and turn.result is not None
        and (turn.result.harness, turn.result.session_id) == (Harness.ANTIGRAVITY.value, session_id)
    )


def _matches_turn(
    interruption: AgyTurnInterruption, agent: UUID, generation: int, turn: OwnerTurnRecord
) -> bool:
    return (
        turn.status is OwnerTurnStatus.RECONCILIATION_REQUIRED
        and (interruption.agent, interruption.generation) == (agent, generation)
        and (
            interruption.inbox_id,
            interruption.operation_id,
            interruption.receipt_digest,
            interruption.generation,
        )
        == (turn.inbox_id, turn.inbox_operation_id, turn.receipt_digest, turn.generation)
    )


def _require_chat_receipt(conn: Connection, agent: UUID, turn: OwnerTurnRecord) -> None:
    result = conn.execute(
        """
        SELECT receipt.principal, receipt.operation_key, receipt.generation, receipt.digest
        FROM owner_inbox_receipts AS receipt JOIN owner_inbox AS inbox ON inbox.id = receipt.inbox_id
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
