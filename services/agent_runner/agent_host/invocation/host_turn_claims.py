from __future__ import annotations

from dataclasses import replace
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import TypeGuard
from uuid import UUID

from loguru import logger

from base.agents.inbox.host_write import NotCurrentHostError
from base.agents.inbox.sqlite_store import (
    HostInboundFact,
    read_inbound_fact,
    read_inbound_facts,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    latest_completed,
    latest_turn,
    read_turn,
    upgrade_turn_schema_for_interruption,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HARNESS_TURN_KIND,
    HostTurnFailure,
    HostTurnInput,
    HostTurnRecord,
    HostTurnStatus,
)

INBOX_PAGE_SIZE = 128
_TURN_INBOUND_KINDS = frozenset({"chat", "message", HARNESS_TURN_KIND})
_BLOCKS_ADMISSION = frozenset({HostTurnStatus.RUNNING, HostTurnStatus.RECONCILIATION_REQUIRED})


def require_running_claim(conn: Connection, request: HostTurnInput) -> HostTurnRecord:
    """Validate that an active turn claim still matches the inbox receipt."""
    receipt = request.inbound.receipt
    claim = read_turn(conn, receipt.inbox_id)
    if (
        claim is None
        or claim.status is not HostTurnStatus.RUNNING
        or claim.generation != request.generation
        or not claim.matches(request.inbound.receipt)
        or read_inbound_fact(conn, receipt.agent, receipt.inbox_id) != request.inbound
    ):
        raise NotCurrentHostError("No matching owner turn claim")
    return claim


def allow_interruption(conn: Connection) -> bool:
    """Upgrade the per-agent turn journal schema in-place for interruption rows."""
    _ = conn.execute("SAVEPOINT host_turn_interruption")
    try:
        upgrade_turn_schema_for_interruption(conn)
    except (SQLiteError, ValueError):
        _ = conn.execute("ROLLBACK TO host_turn_interruption")
        logger.opt(exception=True).warning(
            "Could not upgrade the host turn journal for interruption"
        )
        return False
    finally:
        _ = conn.execute("RELEASE host_turn_interruption")
    return True


def uncertain_turn(running: HostTurnRecord) -> HostTurnRecord:
    """Transition a running turn claim to RECONCILIATION_REQUIRED(EXECUTION_UNCERTAIN)."""
    return replace(
        running,
        status=HostTurnStatus.RECONCILIATION_REQUIRED,
        failure_reason=HostTurnFailure.EXECUTION_UNCERTAIN,
    )


def is_restart_recoverable(turn: HostTurnRecord | None) -> TypeGuard[HostTurnRecord]:
    """Return True when a turn was interrupted cleanly or carries legacy daemon_restart state."""
    if turn is None:
        return False
    return turn.status is HostTurnStatus.RUNNING or (
        turn.status is HostTurnStatus.RECONCILIATION_REQUIRED
        and turn.failure_reason is HostTurnFailure.DAEMON_RESTART
    )


def require_claim_receipt(conn: Connection, agent: UUID, claim: HostTurnRecord) -> None:
    """Verify the claim still matches its authoritative inbox receipt."""
    fact = read_inbound_fact(conn, agent, claim.inbox_id)
    if fact is None or not claim.matches(fact.receipt):
        raise ValueError("owner turn no longer matches its accepted inbox receipt")


def validate_claim(
    conn: Connection, agent: UUID, claim: HostTurnRecord, *, current_generation: int
) -> None:
    """Verify a claim's host generation and inbox receipt match local authority."""
    if claim.generation > current_generation:
        raise ValueError("owner turn was claimed by an uncommitted generation")
    require_claim_receipt(conn, agent, claim)


def _next_inbound(conn: Connection, agent: UUID, *, after_id: int) -> HostInboundFact | None:
    while rows := read_inbound_facts(conn, agent, after_id=after_id, limit=INBOX_PAGE_SIZE):
        for row in rows:
            if row.kind in _TURN_INBOUND_KINDS:
                return row
        after_id = rows[-1].receipt.inbox_id
    return None


def claim_input(conn: Connection, agent: UUID, generation: int) -> HostTurnInput | None:
    """Admit the next runnable chat/message inbox item when no turn blocks admission."""
    existing = has_turn_schema(conn)
    current = latest_turn(conn) if existing else None
    if current is not None:
        validate_claim(conn, agent, current, current_generation=generation)
        if current.status in _BLOCKS_ADMISSION:
            return None
    fact = _next_inbound(conn, agent, after_id=0 if current is None else current.inbox_id)
    if fact is None:
        return None
    if fact.receipt.generation > generation:
        raise ValueError("inbox receipt belongs to a future owner generation")
    previous = current if current is not None and current.result else None
    if previous is None and existing:
        previous = latest_completed(conn)
    if previous is not None and previous is not current:
        validate_claim(conn, agent, previous, current_generation=generation)
    return HostTurnInput(fact, generation, None if previous is None else previous.result)
