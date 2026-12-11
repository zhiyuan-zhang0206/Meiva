# meiva:note
# One permanent provider rejection, or one external-harness turn halted without an answer (quota
# exhaustion, a stalled turn), stops background wakes. A fresh operator chat or restart can retry
# under the recovery gates. Successful model progress clears the durable halt, and releasing the
# agent (`release_resources`) clears any active recovery
# halt. No reset time is read from the provider and no timer resumes the agent. No billing batch
# recovery is provided.

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final, LiteralString

import psycopg
from psycopg import sql
from psycopg.rows import class_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from base.agents.incarnation.write_lease import runtime_write_is_current
from base.agents.messages.envelope import sender_class
from base.agents.messages.harness_input_key import HANDBACK_COUNT_FIELD
from base.db.protocols import AsyncConnectionLike, AsyncCursor, AsyncPool
from base.db.transaction import async_write_transaction
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError

HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS = 1

SUPPRESS_REASON_PERMANENT_REJECT = "permanent_provider_reject"

# The tripped window is "until human" in practice: long enough that no
# automatic path resumes on a mere timer, finite so the column stays
# representable everywhere (no `infinity` datetime edge cases).
HALT_SUPPRESSION_WINDOW_S = 3650 * 24 * 3600.0

# Stored reason for an HTTP 402 billing rejection, shared with the classifier.
PERMANENT_REJECT_REASON_BILLING: Final = "billing"
HALT_REASON_TURN_CRASHED: Final = "turn_crashed"

# meiva:note
# Stored halt reasons for an external harness turn that stopped before it delivered anything, its
# inputs handed back to the queue (`agent/graph/claim/harness_inbox.py::settle_halted_turn`): the
# harness ran out of quota (HTTP 429 / usage limit), or the turn stalled, no harness event within
# the agent's `harness_turn_stall_seconds`.
HALT_REASON_QUOTA_EXHAUSTED: Final = "quota_exhausted"
HALT_REASON_TURN_STALLED: Final = "turn_stalled"
HALT_REASON_HARNESS_AUTH: Final = "harness_authentication"
HALT_REASON_PREPARATION_IMPORT: Final = "preparation_import_required"
HARNESS_HALT_REASONS: Final = (
    HALT_REASON_QUOTA_EXHAUSTED,
    HALT_REASON_TURN_STALLED,
    HALT_REASON_HARNESS_AUTH,
    HALT_REASON_PREPARATION_IMPORT,
)

_COUNT_REJECTED_TURN: LiteralString = (
    "UPDATE agents_meta SET permanent_reject_streak = permanent_reject_streak + 1, "
    "last_permanent_reject_reason = %s, recovery_halted_at = clock_timestamp() "
    "WHERE id = %s RETURNING permanent_reject_streak, recovery_halted_at"
)

_HOLD_PRE_HALT_INBOUNDS: LiteralString = (
    "UPDATE inbound_messages SET recovery_held_at = %s "
    "WHERE agent_id = %s AND status IN ('pending', 'claimed') AND recovery_held_at IS NULL"
)

# Correlated against the unaliased agents_meta row. This is the SQL half of the
# breaker the automatic-recovery gates embed; keep the literal
# in sync with HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS (asserted by
# tests/components/base/test_recovery_breaker.py).
RECOVERY_BREAKER_CLEAR: LiteralString = "permanent_reject_streak < 1"

ACTIVE_RECOVERY_HALT: LiteralString = (
    f"NOT ({RECOVERY_BREAKER_CLEAR}) AND agents_meta.recovery_halted_at IS NOT NULL"
)


@dataclass(frozen=True)
class _StreakRow:
    permanent_reject_streak: int
    recovery_halted_at: datetime


async def _record_halt_rows(
    conn: AsyncConnectionLike, agent_id: int, reason: str, *, missing_context: str
) -> _StreakRow:
    async with conn.cursor(row_factory=class_row(_StreakRow)) as cur:
        _ = await cur.execute(_COUNT_REJECTED_TURN, (reason, agent_id))
        row = await cur.fetchone()
    if row is None:
        raise RuntimeError(f"agent {agent_id} disappeared while {missing_context}")
    await conn.execute(_HOLD_PRE_HALT_INBOUNDS, (row.recovery_halted_at, agent_id))
    return row


async def record_permanent_reject_turn(
    pool: AsyncConnectionPool,
    agent_id: int,
    reason: str,
    *,
    incarnation: RuntimeIncarnation | None = None,
) -> int:
    """Count a rejected turn and set its suppression window under the same row lock.

    The durable streak remains in force when the secondary window write fails.

    `reason` is the ``_circuit_reason`` class of THIS rejection; it is
    recorded beside the streak (``last_permanent_reject_reason``) so durable
    diagnostics can identify the cause of the halt. Callers keep this
    best-effort (log-and-continue on failure): the breaker must never mask
    the original provider rejection.
    """
    async with async_write_transaction(pool) as conn:
        if not await runtime_write_is_current(agent_id, incarnation, conn):
            raise StaleIncarnationError(f"stale recovery write for agent {agent_id}")
        row = await _record_halt_rows(
            conn, agent_id, reason, missing_context="recording a permanent rejection"
        )
        if row.permanent_reject_streak >= HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS:
            try:
                async with conn.transaction():
                    await _suppress_permanent_reject(conn, agent_id)
            except psycopg.Error:
                logger.opt(exception=True).warning(
                    "failed to suppress automatic wakes via a deadline for halted agent {agent_id}",
                    agent_id=agent_id,
                )
    return row.permanent_reject_streak


# meiva:note
# Halt an agent whose harness turn stopped without an answer (`HARNESS_HALT_REASONS`), inside the
# caller's transaction (the one that requeues the turn's rows, so the rows are never pending on an
# agent that is not halted). The same streak as a permanent rejection, and the same way out: a fresh
# chat or an operator restart (`admit_pending_wake`), then a completed turn. No wake window is written.
async def record_harness_halt(conn: AsyncConnectionLike, agent_id: int, reason: str) -> None:
    if reason not in HARNESS_HALT_REASONS:
        raise ValueError(f"unknown harness halt reason {reason!r}")
    _ = await _record_halt_rows(
        conn, agent_id, reason, missing_context=f"recording a {reason} halt"
    )


# meiva:note
# The caller already holds the row lock from the streak bump. Leave the original
# permanent window in place on another rejection; this halt supersedes a cooldown.
async def _suppress_permanent_reject(conn: psycopg.AsyncConnection, agent_id: int) -> None:
    await conn.execute(
        "UPDATE agents_meta "
        "SET wake_suppressed_until = clock_timestamp() + make_interval(secs => %s), "
        "    wake_suppress_reason = %s "
        "WHERE id = %s "
        "  AND (wake_suppress_reason IS DISTINCT FROM %s "
        "       OR wake_suppressed_until IS NULL "
        "       OR wake_suppressed_until < now())",
        (
            HALT_SUPPRESSION_WINDOW_S,
            SUPPRESS_REASON_PERMANENT_REJECT,
            agent_id,
            SUPPRESS_REASON_PERMANENT_REJECT,
        ),
    )


_AGENT_PREFIX: Final = "agent:"
_EXTERNAL_AGENT_PREFIX: Final = "external_agent:"


def is_operator_recovery_source(source: str, target_agent_id: int) -> bool:
    kind = sender_class(source)
    if kind == "user":
        return True
    if kind != "agent":
        return False
    if source.startswith(_AGENT_PREFIX):
        ident = source.removeprefix(_AGENT_PREFIX)
        return ident.isascii() and ident.isdigit() and source != f"{_AGENT_PREFIX}{target_agent_id}"
    return source.startswith(_EXTERNAL_AGENT_PREFIX) and len(source) > len(_EXTERNAL_AGENT_PREFIX)


# meiva:note
# Correlated against inbound m and the unaliased agents_meta row. Whitelist operator sources
# (human user, another peer agent, or a named external agent), matching
# `is_operator_recovery_source` (locked by tests/components/base/test_recovery_breaker.py).
# Automation (`watcher:*`, `shell:*`, `schedule:*`), self, and system sources are excluded.
# Committed pre-halt pending/claimed rows are stamped with `recovery_held_at` under the
# agents_meta lock so concurrent post-halt commits stay eligible despite `now()` vs
# `clock_timestamp()` skew; legacy halts without `recovery_halted_at` keep their old cutoff.
OPERATOR_RECOVERY_SOURCE: LiteralString = (
    "(m.source = 'user' "
    "OR (m.source ~ '^agent:[0-9]+$' AND m.source <> ('agent:' || agents_meta.id::text)) "
    "OR (starts_with(m.source, 'external_agent:') "
    "AND length(m.source) > length('external_agent:')))"
)
FRESH_RECOVERY_CHAT: LiteralString = (
    f"{OPERATOR_RECOVERY_SOURCE} "
    "AND ("
    "(agents_meta.recovery_halted_at IS NOT NULL AND m.recovery_held_at IS NULL) "
    "OR (agents_meta.recovery_halted_at IS NULL "
    "AND m.created_at > COALESCE(agents_meta.last_turn_fatal_at, agents_meta.status_changed_at))"
    ") "
    f"AND jsonb_exists(COALESCE(m.payload, '{{}}'::jsonb), '{HANDBACK_COUNT_FIELD}') IS FALSE"
)

# meiva:note
# Correlated against the unaliased agents_meta row. NULL refuses the wake;
# FALSE admits without touching the halt. TRUE admits a fresh chat. An
# authentication halt also needs its original isolation and a verified credential revision.
# A claimed command must be settled even when the owner has halted.
# A pending command needs operator intent: the claim itself cannot precede admission.
PENDING_WAKE_RETRIES_HALT: LiteralString = (
    f"CASE WHEN {RECOVERY_BREAKER_CLEAR} OR EXISTS ("  # noqa: S608
    "SELECT 1 FROM inbound_messages m WHERE m.agent_id=agents_meta.id "
    "AND m.kind='restart' "
    "AND (m.status='claimed' OR (m.status='pending' "
    f"AND {OPERATOR_RECOVERY_SOURCE}))) THEN FALSE "
    f"WHEN agents_meta.last_permanent_reject_reason = '{HALT_REASON_PREPARATION_IMPORT}' THEN NULL "
    "WHEN EXISTS (SELECT 1 FROM inbound_messages m WHERE m.agent_id=agents_meta.id "
    f"AND m.status='pending' AND m.kind='chat' AND {FRESH_RECOVERY_CHAT}) THEN TRUE END"
)


async def admit_pending_wake(pool: AsyncPool, agent_id: int) -> bool:
    async with async_write_transaction(pool) as conn, conn.cursor() as cur:
        # meiva:note
        # Take a new SQL snapshot after acquiring the owner lock. Halt and
        # handback commit under that same lock, including the inbox rows.
        await cur.execute("SELECT id FROM agents_meta WHERE id=%s FOR UPDATE", (agent_id,))
        if await cur.fetchone() is None:
            return False
        return await admit_pending_wake_locked(conn, agent_id)


async def admit_pending_wake_locked(conn: AsyncConnectionLike, agent_id: int) -> bool:
    async with conn.cursor() as cur:
        _ = await cur.execute(
            f"SELECT {PENDING_WAKE_RETRIES_HALT} FROM agents_meta WHERE id=%s",  # noqa: S608
            (agent_id,),
        )
        row = await cur.fetchone()
        if row is None or row[0] is None:
            return False
        if row[0] is True:
            await clear_permanent_reject_halt(cur, agent_id)
        return True


# meiva:note
# The streak, reason, cutoff and breaker-owned until-human window leave together.
# The stranded-wake cooldown belongs to another writer and survives this reset.
# Authentication clears with the exact verified retirement receipt under the owner's lock;
# releasing the agent (`clear_recovery_halt`) clears any active recovery halt unconditionally.
_CLEAR_PERMANENT_REJECT_HALT: LiteralString = (
    "UPDATE agents_meta SET permanent_reject_streak = 0, "
    "last_permanent_reject_reason = NULL, recovery_halted_at = NULL, "
    "wake_suppressed_until = CASE WHEN wake_suppress_reason = %s THEN NULL "
    "ELSE wake_suppressed_until END, "
    "wake_suppress_reason = CASE WHEN wake_suppress_reason = %s THEN NULL "
    "ELSE wake_suppress_reason END"
)
_CLEAR_RETRYABLE_HALT: LiteralString = (
    _CLEAR_PERMANENT_REJECT_HALT
    + " WHERE id = %s AND last_permanent_reject_reason IS DISTINCT FROM %s"
)


def retryable_halt_clear_assignments() -> sql.Composed:
    retryable = sql.SQL("last_permanent_reject_reason IS DISTINCT FROM {}").format(
        sql.Literal(HALT_REASON_HARNESS_AUTH)
    )
    breaker_window = retryable + sql.SQL(" AND wake_suppress_reason = {}").format(
        sql.Literal(SUPPRESS_REASON_PERMANENT_REJECT)
    )
    return sql.SQL(", ").join(
        sql.SQL("{column}=CASE WHEN {condition} THEN {value} ELSE {column} END").format(
            column=sql.Identifier(column), condition=condition, value=sql.Literal(value)
        )
        for column, condition, value in (
            ("permanent_reject_streak", retryable, 0),
            ("last_permanent_reject_reason", retryable, None),
            ("recovery_halted_at", retryable, None),
            ("wake_suppressed_until", breaker_window, None),
            ("wake_suppress_reason", breaker_window, None),
        )
    )


async def clear_recovery_halt(conn: AsyncConnectionLike, agent_id: int) -> None:
    _ = await conn.execute(
        _CLEAR_PERMANENT_REJECT_HALT + " WHERE id = %s",
        (
            SUPPRESS_REASON_PERMANENT_REJECT,
            SUPPRESS_REASON_PERMANENT_REJECT,
            agent_id,
        ),
    )


async def clear_permanent_reject_halt(cur: AsyncCursor[tuple[object, ...]], agent_id: int) -> None:
    await cur.execute(
        _CLEAR_RETRYABLE_HALT,
        (
            SUPPRESS_REASON_PERMANENT_REJECT,
            SUPPRESS_REASON_PERMANENT_REJECT,
            agent_id,
            HALT_REASON_HARNESS_AUTH,
        ),
    )


def clear_permanent_reject_halt_sync(cur: psycopg.Cursor, agent_id: int) -> None:
    cur.execute(
        _CLEAR_RETRYABLE_HALT,
        (
            SUPPRESS_REASON_PERMANENT_REJECT,
            SUPPRESS_REASON_PERMANENT_REJECT,
            agent_id,
            HALT_REASON_HARNESS_AUTH,
        ),
    )


async def clear_preparation_import_halt(conn: AsyncConnectionLike, agent_id: int) -> None:
    _ = await conn.execute(
        _CLEAR_PERMANENT_REJECT_HALT + " WHERE id = %s AND last_permanent_reject_reason = %s",
        (
            SUPPRESS_REASON_PERMANENT_REJECT,
            SUPPRESS_REASON_PERMANENT_REJECT,
            agent_id,
            HALT_REASON_PREPARATION_IMPORT,
        ),
    )


async def clear_verified_harness_auth_halt(
    conn: AsyncConnectionLike, agent_id: int, *, revision: str, expected_retirement: object
) -> bool:
    changed = await conn.execute(
        _CLEAR_PERMANENT_REJECT_HALT + ", harness_auth_retirement = harness_auth_retirement || "
        "jsonb_build_object('resumed_credential_revision',%s::text) WHERE id=%s "
        "AND last_permanent_reject_reason=%s AND harness_auth_retirement=%s::jsonb",
        (
            SUPPRESS_REASON_PERMANENT_REJECT,
            SUPPRESS_REASON_PERMANENT_REJECT,
            revision,
            agent_id,
            HALT_REASON_HARNESS_AUTH,
            Jsonb(expected_retirement),
        ),
    )
    return changed.rowcount == 1
