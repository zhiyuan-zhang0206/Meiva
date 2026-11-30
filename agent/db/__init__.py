"""Kernel-side asynchronous queue operations. AgentHost owns runtime admission, status, leases and Redis subscriptions; graph nodes claim and reconcile durable inbound messages."""

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import NamedTuple, TypeVar
from weakref import WeakKeyDictionary

import psycopg
from psycopg import sql
from psycopg.rows import class_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from agent.db.lifecycle_sql import LIFECYCLE_COMMAND_HEAD
from agent.db.native_settlement import NATIVE_CLAIM_LEASE
from agent.ownership.inbound import lock_inbound_owner
from base.agents.inbox.wake import publish_inbound_wake
from base.agents.messages.inbound import (
    InterruptReason,
    InterruptScope,
    business_inbound_payload,
    not_passive_inbound,
)
from base.api_contracts.agent_contract import AgentStatus
from base.db import Database
from base.db.rows import IdRow, aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.events.live.bus import EventBus
from base.host.boundary.json_values import is_object_dict
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.stop_timing import RESTART_INTERRUPT_GRACE_S

# meiva:note
# Claim is a hot scheduling boundary, not a general database query. Bound both
# waiting for a client-pool slot and waiting on ownership row locks; a timeout
# unwinds the transaction and lets the host scheduler retry
# from the durable inbound row on a later round. The bound is the pool's own acquire
# timeout, capped here.
CLAIM_ACQUIRE_TIMEOUT_CAP_S = 5.0


_CT = TypeVar("_CT", bound=psycopg.AsyncConnection[tuple[object, ...]])


@dataclass
class _BorrowSpan:
    slot_wait_ms: float = 0.0
    check_ms: float = 0.0
    check_attempts: int = 0


class LoggingConnectionPool(AsyncConnectionPool[_CT]):
    """`AsyncConnectionPool` that names a slow or timed-out connection borrow.

    The pool's `getconn` wait is the agent's only DB backpressure, and its
    default is a silent multi-second block — which is exactly why a transiently
    unresponsive Postgres reads as a mystery node stall rather than a DB
    problem. This override times every borrow: a slow-but-served one logs a
    WARNING, a `PoolTimeout` an ERROR, both tagged with `pool_name`, so a degraded pg
    surfaces in the agent log at the moment it happens. Behaviour is otherwise
    identical to the base pool (the exception still propagates).
    """

    def __init__(
        self,
        conninfo: str = "",
        *,
        pool_name: str,
        slow_acquire_warn_seconds: float,
        **kwargs: object,
    ) -> None:
        # meiva:note
        # The borrow in flight on each task of THIS pool: `_getconn_unchecked` and
        # `_check_connection` run inside that task and add their share to its span.
        # meiva:link agent/db/docs/db.md
        self._pool_name = pool_name
        self._slow_acquire_warn_seconds = slow_acquire_warn_seconds
        self._borrow_spans: WeakKeyDictionary[asyncio.Task[object], _BorrowSpan] = (
            WeakKeyDictionary()
        )
        super().__init__(conninfo, **kwargs)  # pyright: ignore[reportArgumentType]

    def _acquire_stats(self) -> dict[str, int]:
        """Stable diagnostic fields across psycopg-pool versions and states."""
        stats = self.get_stats()
        return {
            "pool_size": stats.get("pool_size", 0),
            "pool_available": stats.get("pool_available", 0),
            "requests_waiting": stats.get("requests_waiting", 0),
            "connections_errors": stats.get("connections_errors", 0),
        }

    async def _getconn_unchecked(self, timeout: float) -> _CT:
        # Includes the pool lock and client-side queue, not server-side PgBouncer wait.
        started = monotonic()
        try:
            return await super()._getconn_unchecked(timeout)
        finally:
            task = asyncio.current_task()
            span = self._borrow_spans.get(task) if task is not None else None
            if span is not None:
                span.slot_wait_ms += (monotonic() - started) * 1000

    async def _check_connection(self, conn: _CT) -> None:
        started = monotonic()
        try:
            await super()._check_connection(conn)
        finally:
            task = asyncio.current_task()
            span = self._borrow_spans.get(task) if task is not None else None
            if span is not None:
                span.check_ms += (monotonic() - started) * 1000
                span.check_attempts += 1

    async def getconn(self, timeout: float | None = None) -> _CT:
        t0 = monotonic()
        span = _BorrowSpan()
        task = asyncio.current_task()
        assert task is not None  # noqa: S101 — async pool borrow runs in a task
        self._borrow_spans[task] = span
        try:
            conn = await super().getconn(timeout=timeout)
        except PoolTimeout:
            stats = self._acquire_stats()
            logger.error(
                "[db pool] {name} acquire timed out after {elapsed:.1f}s "
                "(max_size={mx}, size={pool_size}, available={pool_available}, "
                "waiting={requests_waiting}, connection_errors={connections_errors}) "
                "— Postgres unreachable or the client pool is saturated",
                event="db_pool_acquire_timeout",
                name=self._pool_name,
                elapsed=monotonic() - t0,
                slot_wait_ms=span.slot_wait_ms,
                check_ms=span.check_ms,
                check_attempts=span.check_attempts,
                mx=self.max_size,
                **stats,
            )
            raise
        else:
            elapsed = monotonic() - t0
            if elapsed >= self._slow_acquire_warn_seconds:
                stats = self._acquire_stats()
                logger.warning(
                    "[db pool] {name} acquire took {elapsed:.1f}s "
                    "(size={pool_size}, available={pool_available}, "
                    "waiting={requests_waiting}, connection_errors={connections_errors})",
                    event="db_pool_acquire_slow",
                    name=self._pool_name,
                    elapsed=elapsed,
                    slot_wait_ms=span.slot_wait_ms,
                    check_ms=span.check_ms,
                    check_attempts=span.check_attempts,
                    **stats,
                )
            return conn
        finally:
            del self._borrow_spans[task]


# meiva:note
# One inbound row returned by `claim_inbound_batch`.
#
# `source` is the message channel ('system' / 'user' / 'agent:N' / 'watcher:N' / 'schedule:N' etc.); the
# claim node uses it via `base/agents/messages/envelope.py:wrap_inbound` to add an envelope
# prefix for kind='chat'; lifecycle kinds directly assemble the marker text
# without going through wrap_inbound.
class ClaimedInbound(NamedTuple):
    id: int
    agent_id: int
    content: str
    kind: str
    source: str
    payload: dict[str, object] | None = None
    created_at: datetime | None = None
    claimed_at: datetime | None = None
    # meiva:note
    # Internal dispatch fact: the claimed restart/terminate command, never payload input.
    durable_lifecycle: bool = False
    trace_context: dict[str, object] | None = None

    # meiva:note
    # The eight `RETURNING` columns of a claim, matched by type rather than trusted: a row of
    # another shape fails here, naming the class, instead of carrying an unchecked value into the
    # envelope the claim node builds from it. `payload` is jsonb, which psycopg hands back as a
    # `dict` of whatever the writer put there, so it goes through `is_object_dict`.
    @classmethod
    def from_row(cls, row: tuple[object, ...]) -> "ClaimedInbound":
        carrier = row[8] if len(row) > 8 else None
        match row[:8]:
            case (
                int() as id_,
                int() as agent_id,
                str() as content,
                str() as kind,
                str() as source,
                object() as raw_payload,
                object() as raw_created,
                object() as raw_claimed,
            ) if (
                (raw_payload is None or is_object_dict(raw_payload))
                and (raw_created is None or isinstance(raw_created, datetime))
                and (raw_claimed is None or isinstance(raw_claimed, datetime))
            ):
                return cls(
                    id_,
                    agent_id,
                    content,
                    kind,
                    source,
                    raw_payload,
                    raw_created,
                    raw_claimed,
                    trace_context=carrier if is_object_dict(carrier) else None,
                )
            case _:
                raise TypeError("a claimed inbound row has columns of unexpected types")


_MAX_SPAWNER_ANCESTOR_DEPTH = 32
_LIVE_STATUSES = (AgentStatus.RUNNING.value, AgentStatus.IDLING.value)
# meiva:note
# The nearest live birth ancestor: a recursive walk over the immutable `agent:<id>` spawn edge
# only, stopping before a cycle and returning the shallowest live row.
_NEAREST_LIVE_ANCESTOR_SQL = (
    "WITH RECURSIVE spawner_walk(agent_id, spawner, status, path, depth) "
    "AS ("
    "  SELECT id, born_spawner, status, ARRAY[id], 0 "
    "  FROM agents_meta WHERE id = %s "
    "  UNION ALL "
    "  SELECT parent.id, parent.born_spawner, parent.status, "
    "         walk.path || parent.id, walk.depth + 1 "
    "  FROM spawner_walk walk "
    "  JOIN agents_meta parent "
    "    ON parent.id = substring(walk.spawner FROM '^agent:([0-9]+)$')::bigint "
    "  WHERE walk.depth < %s AND NOT parent.id = ANY(walk.path)"
    ") "
    "SELECT agent_id AS id FROM spawner_walk "
    "WHERE depth > 0 AND status = ANY(%s) "
    "ORDER BY depth ASC LIMIT 1"
)
_FATAL_PROVIDER_REPORT_LOCATION = "agent.turn.runloop._handle_fatal_llm_error"


async def enqueue_fatal_provider_report_to_nearest_alive_ancestor(
    pool: AsyncConnectionPool,
    failed_agent_id: int,
    *,
    db: Database,
    bus: EventBus,
    error_class: str,
    provider: str | None,
    vendor: str | None,
    status: int | None,
    reason: str,
    occurred_at: datetime,
) -> int | None:
    """Deliver a metadata-only permanent-provider report to the nearest live parent.

    The recursive walk follows only the immutable ``agents_meta.born_spawner``
    ``agent:<id>`` edge.
    It deliberately ignores fleet-view relationships and stops when no
    ancestor has the canonical live status-and-lease predicate.
    The note text is assembled from structured classifier fields; it never
    receives the provider exception or agent history, which might contain the
    content that the provider rejected. ``vendor`` is the model's provider key
    — the account the request bills to (deepseek / claude / …); ``provider``
    is the SDK/protocol path that raised (anthropic for DeepSeek's compat
    endpoint). The note names both, vendor first, so the report identifies
    the billed account and not only the path (task #3916).

    Returns the notified ancestor id, or ``None`` when no live birth ancestor
    exists. The inbound transaction commits before its best-effort Redis wake.
    """
    content = (
        f"Descendant agent {failed_agent_id} is blocked after a permanent provider rejection. "
        f"error_class={error_class} vendor={vendor} provider={provider} status={status} reason={reason} "
        f"timestamp={occurred_at.isoformat()} where={_FATAL_PROVIDER_REPORT_LOCATION}"
    )
    # meiva:note
    # Both statements answer one `id` column, so each is read through `aquery_one` with `IdRow`:
    # the cursor is opened per statement and closed, which is why a row of a different shape in
    # the same transaction gets its own row class instead of sharing one positional tuple.
    async with async_write_transaction(pool) as conn:
        ancestor = await aquery_one(
            conn,
            IdRow,
            _NEAREST_LIVE_ANCESTOR_SQL,
            (failed_agent_id, _MAX_SPAWNER_ANCESTOR_DEPTH, list(_LIVE_STATUSES)),
        )
        if ancestor is None:
            return None
        ancestor_id = ancestor.id
        inbound_row = await aquery_one(
            conn,
            IdRow,
            "INSERT INTO inbound_messages (agent_id, content, kind, source, payload) "
            "VALUES (%s, %s, 'system_note', 'system', %s::jsonb) RETURNING id",
            (ancestor_id, content, json.dumps({"note_tag": "agent_reply"})),
        )
        if inbound_row is None:
            raise RuntimeError("expected inbound row after fatal provider ancestor report insert")
        inbound_id = inbound_row.id
    await asyncio.to_thread(publish_inbound_wake, db, bus, ancestor_id, str(inbound_id))
    return ancestor_id


# meiva:note
# Claim the agent's oldest restart/terminate command; None when there is none.
#
#     A command the previous incarnation claimed but never applied is claimed
#     again, so a host that died between the two steps loses nothing.
async def _claim_lifecycle_command[RowT: tuple[object, ...]](
    cur: psycopg.AsyncCursor[RowT], agent_id: int
) -> list[ClaimedInbound] | None:
    await cur.execute(
        sql.SQL(
            "UPDATE inbound_messages SET status='claimed',claimed_at=COALESCE(claimed_at,now()) "
            "WHERE id=({head} FOR UPDATE) "
            "RETURNING id,agent_id,content,kind,source,payload,created_at,claimed_at"
        ).format(head=sql.SQL(LIFECYCLE_COMMAND_HEAD)),
        (agent_id,),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    return [ClaimedInbound.from_row(row)._replace(durable_lifecycle=True)]


async def _refuse_unadmitted_lifecycle[RowT: tuple[object, ...]](
    cur: psycopg.AsyncCursor[RowT], agent_id: int
) -> None:
    await cur.execute(
        "SELECT id FROM inbound_messages WHERE agent_id=%s AND status='pending' "
        "AND kind IN ('restart','terminate') ORDER BY id LIMIT 1 FOR UPDATE",
        (agent_id,),
    )
    if await cur.fetchone() is not None:
        raise RuntimeError("lifecycle claim requires an admitted runtime incarnation")


# meiva:note
# Claim under current runtime ownership in one explicit write transaction.
#
#     Owned restart/terminate commands are claimed serially and returned alone.
#     The internal dispatch fact is minted only by this claim, never from caller
#     payload. Other inbounds remain pending for the successor.
#
#     Without an active lifecycle command, chat becomes claimed for checkpoint
#     reconciliation and other kinds become done. An unowned consumer cannot
#     acknowledge lifecycle work it has no authority to apply.
#
#     The lifecycle-only path leaves the interrupt for the external decision
#     owner, or the ordinary native claim if that owner returns without ACK.
#
#     An external harness owns delivery of chat, system notes and heartbeats
#     (`deliverable_by_harness`): the claim takes only the control rows in front
#     of the first non-passive deliverable row. Passive rows wait to accompany
#     a non-passive input and cannot block control; non-passive queued input
#     and control retain their FIFO order.
async def claim_inbound_batch(
    pool: AsyncConnectionPool,
    agent_id: int,
    *,
    lifecycle_only: bool = False,
    deliverable_by_harness: bool = False,
    incarnation: RuntimeIncarnation | None,
) -> list[ClaimedInbound]:
    lease = incarnation.write_lease if incarnation is not None else None
    native_lease = str(lease.id) if lease is not None and lease.harness == "meiva" else None
    acquire_timeout_s = min(CLAIM_ACQUIRE_TIMEOUT_CAP_S, pool.timeout)
    async with (
        async_write_transaction(pool, timeout=acquire_timeout_s) as conn,
        conn.cursor() as cur,
    ):
        await conn.execute(
            "SELECT set_config('lock_timeout', %s, true)", (f"{acquire_timeout_s:g}s",)
        )
        await lock_inbound_owner(conn, agent_id, incarnation=incarnation)
        await cur.execute(
            "SELECT runtime_owner IS NOT NULL FROM agents_meta WHERE id=%s", (agent_id,)
        )
        runtime = await cur.fetchone()
        runtime_owned = runtime == (True,)
        if runtime_owned:
            accepted = await _claim_lifecycle_command(cur, agent_id)
            if accepted is not None:
                return accepted
        else:
            await _refuse_unadmitted_lifecycle(cur, agent_id)
        if lifecycle_only:
            # meiva:note
            # Claimed commands returned above. A held native runtime has no
            # authority to acknowledge ordinary input in the generic batch.
            return []
        # CASE-on-kind in a single UPDATE keeps the batch grab atomic — chat
        # and non-chat rows in the same batch all commit together. RETURNING
        # order for UPDATE … WHERE id IN (subquery) is heap-scan order, not
        # the subquery's ORDER BY; Python-side sort by created_at re-imposes
        # FIFO.
        await cur.execute(
            sql.SQL(
                "UPDATE inbound_messages SET status = "
                "CASE WHEN kind = 'chat' THEN 'claimed' ELSE 'done' END, "
                "claimed_at = statement_timestamp(), "
                "payload = CASE WHEN kind='chat' AND %s::text IS NOT NULL THEN "
                "COALESCE(payload, '{{}}'::jsonb) - 'native_execution_unknown' "
                "|| jsonb_build_object(%s::text, %s::text, 'harness_reconcile_deferred', 'native') "
                "WHEN kind='interrupt' AND payload->'native_stop_target' IS NOT NULL "
                "THEN payload || jsonb_build_object('native_stop_result', 'target_gone') "
                "ELSE payload END "
                "WHERE id IN ("
                "  SELECT id FROM inbound_messages "
                "  WHERE status = 'pending' AND agent_id = %s "
                "  AND claimed_at IS NULL "
                "  AND (NOT %s OR kind NOT IN ('restart','terminate')) "
                "  AND (NOT %s OR (kind NOT IN ('chat','system_note','heartbeat') AND NOT EXISTS ("
                "    SELECT 1 FROM inbound_messages d WHERE d.agent_id = %s AND d.status = 'pending' "
                "    AND {not_passive} "
                "    AND d.kind IN ('chat','system_note','heartbeat') "
                "    AND (d.created_at, d.id) < (inbound_messages.created_at, inbound_messages.id)"
                "  ))) "
                "  ORDER BY created_at ASC, id ASC "
                "  FOR UPDATE SKIP LOCKED"
                ") RETURNING id, agent_id, content, kind, source, "
                "{business_payload}, created_at, claimed_at, trace_context"
            ).format(
                not_passive=sql.SQL(not_passive_inbound("d")),
                business_payload=sql.SQL(business_inbound_payload()),
            ),
            (
                native_lease,
                NATIVE_CLAIM_LEASE,
                native_lease,
                agent_id,
                runtime_owned,
                deliverable_by_harness,
                agent_id,
            ),
        )
        rows = await cur.fetchall()
        if rows:
            await cur.execute(
                "UPDATE agents_meta "
                "SET wake_suppressed_until=NULL, wake_suppress_reason=NULL "
                "WHERE id=%s AND wake_suppressed_until IS NOT NULL",
                (agent_id,),
            )
    rows.sort(key=lambda r: (r[6], r[0]))  # created_at FIFO, id breaks timestamp ties
    return [ClaimedInbound.from_row(r) for r in rows]


@dataclass(frozen=True)
class _LifecycleKindRow:
    kind: str


@dataclass(frozen=True)
class _AgentMetaLifecycleRow:
    status: str
    termination_source: str | None


# meiva:note
# One claimed chat the finalize pass consumed: its id, kind and content, and how many seconds it
# waited since `created_at`. The column is aliased `AS age_s` so `class_row` binds it by name.
@dataclass(frozen=True)
class _ConsumedRow:
    id: int
    kind: str
    content: str
    age_s: float


# meiva:note
# Consume the claimed rows of this agent under the owner lock.
#
# The queue's done status means consumed, not successfully executed: a claim
# whose execution was interrupted has an unknown result and is never
# redelivered. Used at the compaction boundary and when a turn ends, aborts or
# a runtime is rebuilt. A row claimed for an external harness is handed over and
# not settled: only the harness's own facts settle it (`agent/graph/claim/harness_inbox.py`),
# so no pass here touches it, not even an abort or a rebuilt runtime (`unknown_execution`):
# the next harness turn reconciles it against the harness's durable record and delivers it
# again only when the record has no trace of it. `unknown_execution` is the built-in
# runtime's rule, for every deliverable kind. Co-batched chats deferred before any execution remain
# pending for the fresh context. The caller must hold the admitted identity. A
# missing pool in container/eval mode is a no-op.
async def finalize_claimed_inbounds(
    pool: AsyncConnectionPool | None,
    agent_id: int,
    *,
    incarnation: RuntimeIncarnation | None,
    unknown_execution: bool = False,
) -> int:
    if pool is None:
        return 0
    lifecycle_kind: str | None = None
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=incarnation)
        if incarnation is not None and incarnation.write_lease is not None:
            return 0
        if unknown_execution:
            lrow = await aquery_one(
                conn,
                _LifecycleKindRow,
                "SELECT kind FROM inbound_messages "
                "WHERE agent_id = %s AND kind IN ('restart', 'interrupt', 'terminate') "
                "ORDER BY id DESC LIMIT 1",
                (agent_id,),
            )
            if lrow is not None:
                lifecycle_kind = lrow.kind
            else:
                am_row = await aquery_one(
                    conn,
                    _AgentMetaLifecycleRow,
                    "SELECT status, termination_source FROM agents_meta WHERE id = %s",
                    (agent_id,),
                )
                if am_row is not None and (
                    am_row.status == "terminated"
                    or am_row.termination_source in ("user", "exit", "reaper")
                ):
                    lifecycle_kind = f"meta_{am_row.termination_source or am_row.status}"
        async with conn.cursor(row_factory=class_row(_ConsumedRow)) as cur:
            await cur.execute(
                "UPDATE inbound_messages SET status = 'done', "
                "payload = CASE WHEN %s THEN COALESCE(payload, '{}'::jsonb) "
                "|| jsonb_build_object('consumed_without_execution', true) ELSE payload END "
                "WHERE status = 'claimed' AND agent_id = %s "
                "AND ((kind = 'chat' AND NOT EXISTS (SELECT 1 FROM agents_meta am "
                "      WHERE am.id = %s AND am.harness <> 'meiva')) "
                "     OR (%s AND kind IN ('chat', 'system_note', 'heartbeat') "
                "         AND NOT EXISTS (SELECT 1 FROM agents_meta am "
                "         WHERE am.id = %s AND am.harness <> 'meiva'))) "
                "RETURNING id, kind, content, "
                "EXTRACT(EPOCH FROM (now() - created_at))::float8 AS age_s",
                (unknown_execution, agent_id, agent_id, unknown_execution, agent_id),
            )
            rows = await cur.fetchall()
    for consumed in rows if unknown_execution else ():
        if lifecycle_kind is not None:
            logger.info(
                "claimed inbound {inbound_id} consumed after lifecycle interruption ({lifecycle_kind})",
                event="inbound_reconcile",
                agent_id=agent_id,
                inbound_id=consumed.id,
                kind=consumed.kind,
                age_s=consumed.age_s,
                lifecycle_kind=lifecycle_kind,
                content_preview=consumed.content[:200],
            )
        else:
            logger.warning(
                "claimed inbound {inbound_id} consumed without execution evidence",
                event="inbound_consumed_unknown",
                agent_id=agent_id,
                inbound_id=consumed.id,
                kind=consumed.kind,
                age_s=consumed.age_s,
                content_preview=consumed.content[:200],
            )
    return len(rows)


async def has_pending_inbound_after(
    pool: AsyncConnectionPool,
    agent_id: int,
    after_id: int,
) -> bool:
    """Whether any status='pending' inbound for `agent_id` has id > `after_id`.

    The claim node's terminate veto uses this as a final queue recheck: after
    claiming a batch, a pending row newer than the whole batch means the world
    moved while the exit was being decided — the terminate must yield so the
    fresh message gets processed instead of being stranded by the process death
    (see the veto block in `agent/graph/claim/node.py` claim_node routing).
    """
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT 1 FROM inbound_messages "
            "WHERE status = 'pending' AND agent_id = %s AND id > %s LIMIT 1",
            (agent_id, after_id),
        )
        return await cur.fetchone() is not None


async def has_pending_interrupt(pool: AsyncConnectionSource, agent_id: int) -> bool:
    """Whether a durable external abort is present, without claiming it."""
    return await pending_interrupt_reason(pool, agent_id) is not None


# meiva:note
# Attribute the first queued external abort without claiming its command.
#
#     A status='pending' EXTERNAL interrupt fires: the in-flight llm/exec node
#     polls this (via `subscribe_interrupt`) to abort the current action the
#     moment a pause/terminate lands — without claiming the row; the dispatch
#     itself (interrupt -> idle, terminate -> END, restart -> END and resume) stays
#     in the claim node, the single owner of inbound semantics.
#
#     An interrupt or terminate acts at once. A restart interrupts only after
#     it has waited `RESTART_INTERRUPT_GRACE_S` (its own `created_at`, read on
#     the database clock): most code runs end well inside the grace, and the
#     restart then takes effect at the turn's next boundary without cutting
#     anything short.
#
#     Self-initiated lifecycle (`source='self'`, i.e. `meiva.self.terminate()` /
#     restart from inside the agent's own exec) is EXCLUDED: that path already
#     raises `LifecycleExit` inside the exec child, which the exec node handles
#     directly, so the watcher must not also fire on the agent's own row — doing
#     so would race the clean lifecycle exit with an external interrupt. Only
#     external interrupts (user / admin / peer) need the in-flight abort; the
#     self row is still dispatched normally at claim.
#
#     The one exception is an external harness's foreground (`InterruptScope.LIFECYCLE`):
#     its agent's `meiva.self.terminate()` runs in a shell of the CLI, not in an
#     exec node, so nothing raises `LifecycleExit` and the row would otherwise
#     wait for the CLI's turn to end on its own, which a provider outage the CLI
#     retries forever never does (agent 7600, 2026-11-11). That row interrupts
#     after the same grace a restart waits: the closing words a turn writes after
#     the call arrive within seconds, and a turn that is still running past the
#     grace has nothing left to say. A self restart still waits for the turn.
# meiva:note
# The kind and source of a pending external abort, one field per selected column. A row of another
# width fails in the constructor naming the missing or unexpected column, not in a silent unpack — a
# silently ignored abort would let a paused turn keep running.
@dataclass(frozen=True)
class PendingInterrupt:
    kind: str
    source: str

    # meiva:note
    # The interrupt this row names: a restart is its own reason; an interrupt or terminate is the
    # user's when it carries `source='user'` and the system's otherwise.
    @property
    def reason(self) -> InterruptReason:
        return InterruptReason.for_control(self.kind, self.source)


async def pending_interrupt_reason(
    pool: AsyncConnectionSource, agent_id: int, *, scope: InterruptScope = InterruptScope.ALL
) -> InterruptReason | None:
    async with (
        pool.connection() as conn,
        conn.cursor(row_factory=class_row(PendingInterrupt)) as cur,
    ):
        await cur.execute(
            "SELECT i.kind, i.source FROM inbound_messages i WHERE i.agent_id=%s "
            "AND (i.source <> 'self' OR (%s AND i.kind='terminate' "
            "AND i.created_at <= clock_timestamp() - make_interval(secs => %s))) "
            "AND i.status='pending' AND (i.kind IN ('interrupt','terminate') "
            "OR (i.kind='restart' "
            "AND i.created_at <= clock_timestamp() - make_interval(secs => %s))) "
            "AND (%s OR i.kind <> 'interrupt') AND (%s OR i.kind = 'interrupt') "
            "ORDER BY i.id LIMIT 1",
            (
                agent_id,
                scope is InterruptScope.LIFECYCLE,
                RESTART_INTERRUPT_GRACE_S,
                RESTART_INTERRUPT_GRACE_S,
                scope is not InterruptScope.LIFECYCLE,
                scope is not InterruptScope.FOREGROUND,
            ),
        )
        row = await cur.fetchone()
    return None if row is None else row.reason
