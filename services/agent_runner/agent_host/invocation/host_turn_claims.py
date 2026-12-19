from __future__ import annotations

from dataclasses import replace
from sqlite3 import Connection
from typing import TypeGuard
from uuid import UUID

from base.agents.inbox.host_write import (
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from base.agents.inbox.sqlite_store import (
    HostInboundFact,
    read_inbound_fact,
    read_inbound_facts,
    read_receipt,
)
from base.api_contracts.inbox_delivery import InboxDelivery
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_local import (
    CHAT_INBOUND_KINDS,
    HARNESS_HANDOFF_KIND,
    QUOTA_RETRY_KIND,
    QUOTA_RETRY_PREFIX,
    QUOTA_WARNING_PREFIX,
    is_quota_warning,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    latest_completed,
    latest_turn,
    read_turn,
    steered_foreground,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnInput,
    HostTurnNotFoundError,
    HostTurnRecord,
    HostTurnStatus,
)

INBOX_PAGE_SIZE = 128
_TURN_INBOUND_KINDS = CHAT_INBOUND_KINDS | {"message"}
_BLOCKS_ADMISSION = frozenset({HostTurnStatus.RUNNING, HostTurnStatus.RECONCILIATION_REQUIRED})


def require_running_claim(conn: Connection, request: HostTurnInput) -> HostTurnRecord:
    """Validate that an active turn claim still matches the inbox receipt."""
    receipt = request.inbound.receipt
    claim = read_turn(conn, receipt.inbox_id)
    if (
        claim is None
        or claim.status is not HostTurnStatus.RUNNING
        or not claim.matches(request.inbound.receipt)
        or read_inbound_fact(conn, receipt.agent, receipt.inbox_id) != request.inbound
    ):
        raise NotCurrentHostError("No matching host turn claim")
    return claim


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
        raise ValueError("host turn no longer matches its accepted inbox receipt")


def _next_inbound(
    conn: Connection, agent: UUID, *, after_id: int, existing: bool
) -> HostInboundFact | None:
    while rows := read_inbound_facts(conn, agent, after_id=after_id, limit=INBOX_PAGE_SIZE):
        for row in rows:
            if (
                row.kind in _TURN_INBOUND_KINDS
                and row.kind not in (QUOTA_RETRY_KIND, HARNESS_HANDOFF_KIND)
                and not is_quota_warning(row)
                and (not existing or read_turn(conn, row.receipt.inbox_id) is None)
            ):
                return row
        after_id = rows[-1].receipt.inbox_id
    return None


def next_steering_input(conn: Connection, agent: UUID, *, after_id: int) -> HostInboundFact | None:
    while rows := read_inbound_facts(conn, agent, after_id=after_id, limit=INBOX_PAGE_SIZE):
        for row in rows:
            if is_quota_warning(row) or row.delivery is InboxDelivery.QUEUE:
                continue
            return row if row.kind == "chat" else None
        after_id = rows[-1].receipt.inbox_id
    return None


def claim_input(
    conn: Connection, agent: UUID, *, handoff_id: int | None = None, handoff_wake: bool = False
) -> HostTurnInput | None:
    """Admit the next runnable chat/message inbox item when no turn blocks admission."""
    existing = has_turn_schema(conn)
    current = latest_turn(conn) if existing else None
    if current is not None:
        require_claim_receipt(conn, agent, current)
        if current.status in _BLOCKS_ADMISSION:
            return None
    cursor = _ordinary_cursor(conn) if existing else 0
    handoff = pending_handoff(conn, agent, handoff_id, existing=existing)
    fact = _handoff_wake(conn, handoff, existing=existing, wake=handoff_wake)
    if fact is None and existing:
        fact = _quota_retry(conn, agent, cursor)
    if fact is None:
        fact = _next_inbound(conn, agent, after_id=cursor, existing=existing)
    if fact is None:
        return None
    previous = latest_completed(conn) if existing else None
    if previous is not None and previous is not current:
        require_claim_receipt(conn, agent, previous)
    return HostTurnInput(fact, None if previous is None else previous.result, handoff=handoff)


def pending_handoff(
    conn: Connection, agent: UUID, inbox_id: int | None, *, existing: bool
) -> HostInboundFact | None:
    if inbox_id is None:
        return None
    if (
        existing
        and conn.execute(
            """SELECT 1 FROM host_turns WHERE status = 'completed'
           AND (inbox_id = ? OR json_extract(result_json, '$.handoff_inbox_id') = ?)
           LIMIT 1""",
            (inbox_id, inbox_id),
        ).fetchone()
        is not None
    ):
        return None
    if read_receipt(conn, agent, OriginPrincipal("system"), handoff_delivery_key(inbox_id)):
        return None
    fact = read_inbound_fact(conn, agent, inbox_id)
    if fact is None or fact.kind != HARNESS_HANDOFF_KIND:
        raise ValueError("The active harness handoff has no inbox receipt")
    return fact


def handoff_delivery_key(inbox_id: int) -> OperationKey:
    return OperationKey(f"harness-handoff-delivered:{inbox_id}")


def _handoff_wake(
    conn: Connection, handoff: HostInboundFact | None, *, existing: bool, wake: bool
) -> HostInboundFact | None:
    if not wake or handoff is None:
        return None
    return None if existing and read_turn(conn, handoff.receipt.inbox_id) else handoff


def _quota_retry(conn: Connection, agent: UUID, cursor: int) -> HostInboundFact | None:
    row = object_of(
        conn.execute(
            """
        SELECT input.id FROM host_inbox AS input
        JOIN host_inbox_receipts AS receipt ON receipt.inbox_id = input.id
        WHERE input.id > ? AND input.kind = ?
        AND NOT EXISTS (SELECT 1 FROM host_turns WHERE inbox_id = input.id)
        AND NOT EXISTS (
            SELECT 1 FROM host_inbox_receipts AS original
            WHERE original.inbox_id = CAST(substr(receipt.operation_key, ?) AS INTEGER)
              AND original.principal = 'system'
              AND substr(original.operation_key, 1, ?) = ?
        )
        ORDER BY CAST(substr(receipt.operation_key, ?) AS INTEGER), input.id LIMIT 1
        """,
            (
                cursor,
                QUOTA_RETRY_KIND,
                len(QUOTA_RETRY_PREFIX) + 1,
                len(QUOTA_WARNING_PREFIX),
                QUOTA_WARNING_PREFIX,
                len(QUOTA_RETRY_PREFIX) + 1,
            ),
        ).fetchone
    )
    if row is None:
        return None
    match row:
        case (int() as inbox_id,):
            return read_inbound_fact(conn, agent, inbox_id)
        case _:
            raise ValueError("Invalid quota replay receipt")


def _ordinary_cursor(conn: Connection) -> int:
    steered = (
        "AND NOT EXISTS (SELECT 1 FROM host_turn_steering WHERE inbox_id = host_turns.inbox_id)"
        if conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_turn_steering'"
        ).fetchone()
        is not None
        else ""
    )
    row = object_of(
        conn.execute(
            f"""
        SELECT COALESCE(MAX(inbox_id), 0) FROM host_turns
        WHERE NOT EXISTS (SELECT 1 FROM host_inbox WHERE id = inbox_id AND kind = ?)
        {steered}
        """,  # noqa: S608
            (QUOTA_RETRY_KIND,),
        ).fetchone
    )
    match row:
        case (int() as inbox_id,):
            return inbox_id
        case _:
            raise ValueError("Invalid ordinary inbox cursor")


def foreground_claim(conn: Connection, record: HostTurnRecord) -> HostTurnRecord:
    parent = steered_foreground(conn, record.inbox_id)
    if parent is None or record.status is not HostTurnStatus.RUNNING:
        return record
    root = read_turn(conn, parent[0])
    if root is None or not parent[1]:
        raise HostTurnNotFoundError("Steered input has no active foreground claim")
    return root
