# meiva:note
# Reclaim TTL-expired persistent shell sessions on their home machines.
#
# The 2026-08-27 ruling makes a TTL mandatory for every persistent shell session
# created via ``meiva.shell.sessions.new(ttl=)`` / ``run_background(timeout=)``; the TTL
# is the only reclamation mechanism. Every shell session carries one
# ``agent_shell_ttls`` row, and every expired row is reclaimed the same way: a
# ``shell_kill`` op to the owning agent's machine, then the row is deleted.
#
# The row is deleted only on a definitive verdict (killed / absent /
# machine_absent); an unreachable machine or a version-skewed runner leaves it for
# the next round — deleting the row would orphan the live session. A machine
# absent from the machines registry is definitive too (nothing on it can be dialed
# again under that name — task #4143): the row terminalizes with the
# ``machine_absent`` verdict instead of deferring forever.
#
# One round groups the expired rows by home machine: machines are reclaimed
# concurrently, the rows of one machine one after another, so a slow machine holds
# up only its own rows. Each dispatch runs under a deadline sized from the RPC
# client's own budget.
#
# The owner's ``meiva.shell.sessions.renew()`` extends a live session's deadline
# before it passes; each kill dispatch re-checks the row is still expired first
# (renewal's own ``expires_at > clock_timestamp()`` guard makes the pair airtight),
# so a renewed session is never killed.
#
# Owners are notified (inbound, source ``"system"``) only when the reap interrupted
# a running job (the runner reports whether the session carried live processes at
# kill time); an empty shell's reaping is silent, and an already-absent session
# never notifies. A background session carries a running job, so reclaiming
# one notifies every time. An interruption notice states when the TTL expired and
# how long it was.

from __future__ import annotations

import asyncio
import functools
import logging
from datetime import datetime, timedelta

import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool

from base import telemetry
from base.daemon import round_loop
from base.daemon.loop_health import LoopProgress
from base.db import Database
from base.db.rows import query_all, query_one
from base.db.scan import KeysetScan, PendingAge, isolated_item
from base.db.transaction import write_transaction
from base.events.live.bus import EventBus
from ops.cluster import rpc as cluster_rpc
from services.upkeep.ttl_reaper import shell_plan, stale_plan
from services.upkeep.ttl_reaper.config import TtlReaperConfig
from services.upkeep.ttl_reaper.owner_notice import (
    PASS_BATCH,
    OwnerMessage,
    notify_owner,
    wake_owners,
)
from services.upkeep.ttl_reaper.shell_plan import Settlement, ShellRow

_log = logging.getLogger(__name__)

# meiva:note
# Per-attempt dispatch budget: a reachable runner answers a shell op (kill or probe) in
# milliseconds; an unreachable one fails the connect within this bound. `_MACHINE_CONCURRENCY` is
# how many machines one round works on at once.
_SHELL_OP_TIMEOUT_S = 5.0
_MACHINE_CONCURRENCY = 8

# meiva:note
# Every remote round reconciles tracked rows with the PTY backend. The query is
# grouped by (machine, agent), so it makes one bounded probe per owner instead of
# one probe per shell row.
SWEEP_EVERY_ROUNDS = 1

# meiva:note
# How long a tracking row is exempt from the stale sweep after its own creation. The probe answer
# is a listing read at one instant, and a session's row may exist a moment before the host's
# backend can list the session name, so a young row is never evidence of a dead session. Five
# minutes covers that startup window while keeping missing-session rows short-lived.
STALE_ROW_GRACE = timedelta(minutes=5)


# meiva:note
# Overall deadline for one shell op dispatch (a kill, or a probe of the stale sweep): the RPC
# client's worst case at the per-attempt budget, so it only cuts a dispatch the client's own
# timeout and retry budgets did not. The daemon reads it once into
# `TtlReaperConfig.shell_kill_deadline_s`.
def dispatch_deadline_s(rpc: cluster_rpc.RpcClient) -> float:
    return cluster_rpc.worst_case_dispatch_seconds(rpc.config, _SHELL_OP_TIMEOUT_S)


# meiva:note
# TTL-expired shell tracking rows with their owner's home machine, oldest deadline first.
#
# Schedule sessions never carry rows at all (they have no agent id; the ScheduleManager reaps
# them, see ``services/wake/schedule_manager/manager.py`` ``_launch``). Each row carries
# ``expires_at`` and ``created_at`` so the interruption notice can state when the TTL expired
# and how long it was.
type ShellKey = tuple[int, int]


def _shell_page(
    pool: ConnectionPool,
    scan: KeysetScan[ShellKey],
    limit: int,
    eligible_at: sql.Composable | None,
    eligibility: sql.Composable,
    params: tuple[object, ...],
) -> list[ShellRow]:
    candidates = (
        sql.SQL(" FROM agent_shell_ttls t LEFT JOIN agents_meta m ON m.id=t.agent_id WHERE ")
        + eligibility
    )
    fields = sql.SQL("SELECT t.agent_id,t.session_id,t.expires_at,t.created_at,m.machine")
    with pool.connection() as conn:
        if eligible_at is not None:
            age = query_one(
                conn,
                PendingAge,
                sql.SQL(
                    "SELECT GREATEST(EXTRACT(EPOCH FROM statement_timestamp() - MIN({})), 0)::float8 "
                    "AS age_seconds"
                ).format(eligible_at)
                + candidates,
                params,
            )
            scan.oldest_pending_age_seconds = age.age_seconds if age is not None else 0
        if scan.high is None:
            high = query_one(
                conn,
                ShellRow,
                fields
                + candidates
                + sql.SQL(" ORDER BY t.agent_id DESC,t.session_id DESC LIMIT 1"),
                params,
            )
            if high is None:
                return []
            scan.high = (high.agent_id, high.session_id)
        after = scan.after or (None, None)
        return query_all(
            conn,
            ShellRow,
            fields
            + candidates
            + sql.SQL(
                " AND (%s::bigint IS NULL OR (t.agent_id,t.session_id) > (%s,%s)) "
                "AND (t.agent_id,t.session_id) <= (%s,%s) "
                "ORDER BY t.agent_id,t.session_id LIMIT %s"
            ),
            (*params, after[0], *after, *scan.high, limit),
        )


def expired_shell_rows_blocking(
    pool: ConnectionPool, scan: KeysetScan[ShellKey], limit: int
) -> list[ShellRow]:
    return _shell_page(
        pool,
        scan,
        limit,
        sql.SQL("t.expires_at"),
        sql.SQL("t.expires_at <= statement_timestamp()"),
        (),
    )


def claim_still_expired(cur: psycopg.Cursor, agent_id: int, session_id: int) -> bool:
    """The claim UPDATE; True only while the row is STILL expired.

    The guard compares against ``clock_timestamp()`` — the statement time,
    evaluated after the row lock is acquired — never ``now()`` (transaction
    start). The claim transaction can begin long before the deadline while it
    waits on a busy row; with ``now()`` it would skip a row that expired after
    its transaction started, and it would not serialize correctly against a
    renewal whose own guard also evaluates at statement time (issue #2053).
    """
    cur.execute(
        "UPDATE agent_shell_ttls SET expires_at = expires_at "
        "WHERE agent_id = %s AND session_id = %s AND expires_at <= clock_timestamp()",
        (agent_id, session_id),
    )
    return cur.rowcount == 1


def claim_shell_row_still_expired(pool: ConnectionPool, agent_id: int, session_id: int) -> bool:
    """Re-verify one expired shell row just before dispatching its kill.

    The expired-row select and the kill dispatch are separated by the other
    rows of the machine, and the owner's ``sessions.renew()`` may land in
    between. A no-op UPDATE claims the row only while it is STILL expired
    (rowcount 1); a renewal in the gap makes the claim fail and the round skips
    the kill — the row is no longer expired and would not be selected next round
    either. Combined with renewal's ``expires_at > clock_timestamp()`` write
    guard the pair is airtight: whichever of the claim and the renewal acquires
    the row lock first wins, and the loser re-evaluates at its own statement
    time.
    """
    with write_transaction(pool) as conn, conn.cursor() as cur:
        return claim_still_expired(cur, agent_id, session_id)


# meiva:note
# Drop a reclaimed shell's tracking row and queue `notice` for its owner when there is one.
#
# The caller decides the text (`shell_plan.reclaim_notice`): an empty shell's reaping is silent,
# a reaped background session reads like any other interrupted job. The owner is woken only after
# the row is deleted and the transaction committed.
def delete_shell_row(
    pool: ConnectionPool,
    db: Database,
    bus: EventBus,
    agent_id: int,
    session_id: int,
    *,
    notice: str | None,
) -> None:
    queued: list[OwnerMessage] = []
    with write_transaction(pool) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM agent_shell_ttls WHERE agent_id = %s AND session_id = %s",
                (agent_id, session_id),
            )
        if notice is not None:
            message = notify_owner(conn, agent_id, notice)
            if message is not None:
                queued.append(message)
    wake_owners(db, bus, queued)


# meiva:note
# The one place a shell op leaves this process: `shell_kill` and `shell_probe` share the per-attempt
# budget, the dispatch deadline and the transport errors, so both verdicts are read from one call
# site. Failures travel to the caller unchanged — what an unanswered dial means differs between the
# two ops and stays with each.
async def _dispatch_shell_op(
    rpc: cluster_rpc.RpcClient,
    db: Database,
    machine: str,
    kind: str,
    payload: dict[str, object],
    *,
    deadline_s: float,
) -> dict[str, object]:
    async with asyncio.timeout(deadline_s):
        return await rpc.dispatch_to_machine(
            db, machine, kind, payload, timeout_s=_SHELL_OP_TIMEOUT_S
        )


# meiva:note
# One ``shell_kill`` dispatch settled into a verdict, or None for "defer to the next round".
#
# A machine absent from the machines registry (task #4143) cannot be dialed: the row
# terminalizes with the distinct ``machine_absent`` verdict, because the live-host ``absent``
# means the host answered that the session already ended, while no host exists here to answer
# at all. Deferring would retry the row forever. An unreachable machine, a failed op, a
# malformed answer or a dispatch that outlives `deadline_s` defers: the session may still live.
async def dispatch_shell_kill(
    rpc: cluster_rpc.RpcClient,
    db: Database,
    machine: str,
    agent_id: int,
    session_id: int,
    *,
    deadline_s: float,
) -> Settlement | None:
    try:
        answer = await _dispatch_shell_op(
            rpc,
            db,
            machine,
            "shell_kill",
            {"agent_id": agent_id, "session_id": session_id},
            deadline_s=deadline_s,
        )
    except cluster_rpc.ClusterOpTargetAbsent:
        _log.info(
            "[ttl-reaper] shell %s of agent %s: machine %r is absent from the "
            "registry — terminalizing with the machine_absent verdict",
            session_id,
            agent_id,
            machine,
        )
        return shell_plan.machine_absent_settlement()
    except (cluster_rpc.ClusterOpUnreachable, cluster_rpc.ClusterOpFailed, TimeoutError) as exc:
        _log.warning(
            "[ttl-reaper] shell_kill for agent %s session %s deferred: %r",
            agent_id,
            session_id,
            exc,
        )
        return None
    settlement = shell_plan.settle(answer)
    if settlement is None:
        _log.warning(
            "[ttl-reaper] shell_kill for agent %s session %s returned %r",
            agent_id,
            session_id,
            answer,
        )
    return settlement


# meiva:note
# Reclaim one expired shell on `machine`: the (agent, session) when its row was settled, None
# when the row is left for the next round.
async def reclaim_row(
    pool: ConnectionPool,
    db: Database,
    bus: EventBus,
    machine: str,
    shell: ShellRow,
    config: TtlReaperConfig,
    rpc: cluster_rpc.RpcClient,
) -> tuple[int, int] | None:
    agent_id = shell.agent_id
    session_id = shell.session_id
    if not await asyncio.to_thread(claim_shell_row_still_expired, pool, agent_id, session_id):
        # Renewed between the select and this dispatch — the deadline moved
        # forward, so the session is no longer reaper business.
        _log.info("[ttl-reaper] shell %s of agent %s was renewed — skipping", session_id, agent_id)
        return None
    settlement = await dispatch_shell_kill(
        rpc, db, machine, agent_id, session_id, deadline_s=config.shell_kill_deadline_s
    )
    if settlement is None:
        return None
    notice = shell_plan.reclaim_notice(
        shell,
        settlement,
        zone=config.zone,
        today=config.clock.now().astimezone(config.zone).date(),
    )
    await asyncio.to_thread(delete_shell_row, pool, db, bus, agent_id, session_id, notice=notice)
    telemetry.emit(
        "log",
        "shell_ttl_expired",
        level="info",
        agent_id=agent_id,
        attributes={
            "agent_id": agent_id,
            "session_id": session_id,
            "mode": settlement.verdict,
            "interrupted": settlement.interrupted,
        },
    )
    return agent_id, session_id


async def reap_expired_shells(
    pool: ConnectionPool,
    db: Database,
    bus: EventBus,
    progress: LoopProgress,
    config: TtlReaperConfig,
    rpc: cluster_rpc.RpcClient,
    *,
    scan: KeysetScan[ShellKey] | None = None,
    limit: int = PASS_BATCH,
) -> list[tuple[int, int]]:
    """Kill every TTL-expired shell session on its home machine; return the
    (agent, session) pairs whose rows were settled.

    Machines run concurrently, the rows of one machine in order. A row whose
    owner has no usable home machine is left for the next round. All DB work
    runs via to_thread: the event loop never blocks on psycopg.
    """
    scan = scan if scan is not None else KeysetScan[ShellKey]()
    rows = await asyncio.to_thread(expired_shell_rows_blocking, pool, scan, limit)
    plan = shell_plan.plan_round(rows)
    for shell in plan.unplaced:
        _log.warning(
            "[ttl-reaper] shell %s of agent %s has unknown machine — deferring",
            shell.session_id,
            shell.agent_id,
        )
    reaped: list[tuple[int, int]] = []

    async def reclaim_machine(batch: shell_plan.MachineBatch) -> None:
        for shell in batch.shells:
            with isolated_item(
                "ttl-expired", f"agent {shell.agent_id} shell {shell.session_id}", on_skip=scan.skip
            ):
                settled = await reclaim_row(pool, db, bus, batch.machine, shell, config, rpc)
                if settled is not None:
                    reaped.append(settled)
            progress.beat()

    await round_loop.fan_out(
        [functools.partial(reclaim_machine, batch) for batch in plan.batches],
        concurrency=_MACHINE_CONCURRENCY,
        progress=progress,
    )
    scan.advance([(row.agent_id, row.session_id) for row in rows], limit)
    return reaped


# meiva:note
# Unexpired tracking rows old enough for the stale sweep, one batch per sweep, with their owner's
# home machine.
#
# These are the rows no reaper phase reaches by deadline: `expires_at <= now()` belongs to the kill
# path above, and the sweep is the only reader of the rest. A row whose owner has no usable machine
# is filtered out here rather than returned for a later round — it cannot be swept at all, and
# letting it into the batch would fill every sweep with rows that can never settle.
_STALE_ELIGIBILITY = sql.SQL(
    "t.expires_at > statement_timestamp() AND t.created_at < statement_timestamp() - %s "
    "AND m.machine IS NOT NULL AND m.machine <> %s"
)


def stale_shell_rows_blocking(
    pool: ConnectionPool, scan: KeysetScan[ShellKey] | None = None, limit: int = PASS_BATCH
) -> list[ShellRow]:
    return _shell_page(
        pool,
        scan if scan is not None else KeysetScan[ShellKey](),
        limit,
        None,
        _STALE_ELIGIBILITY,
        (STALE_ROW_GRACE, shell_plan.UNKNOWN_MACHINE),
    )


# meiva:link services/docs/gateway_side/ttl_reaper.md
def _oldest_absent_shell_age(pool: ConnectionPool, now: datetime) -> float:
    with pool.connection() as conn:
        age = query_one(
            conn,
            PendingAge,
            sql.SQL("""
            SELECT GREATEST(EXTRACT(EPOCH FROM %s::timestamptz
                - MIN(GREATEST(t.created_at, p.last_probe_at)) - %s::interval), 0)::float8
                AS age_seconds
            FROM agent_shell_ttls t
            JOIN agents_meta m ON m.id=t.agent_id
            LEFT JOIN machines registered ON registered.name=m.machine
            LEFT JOIN machine_probe p ON p.machine_name=m.machine
            WHERE registered.name IS NULL
              AND (p.last_probe_at IS NULL OR p.last_probe_at < %s::timestamptz - %s::interval)
              AND
            """)
            + _STALE_ELIGIBILITY,
            (
                now,
                STALE_ROW_GRACE,
                now,
                STALE_ROW_GRACE,
                STALE_ROW_GRACE,
                shell_plan.UNKNOWN_MACHINE,
            ),
        )
    return age.age_seconds if age is not None else 0


# meiva:note
# When anything last recorded a probe of `machine`, or None when nothing ever did.
#
# The registry can lose a live machine (a rebuild, a restore, a rename, a bad bulk update), and
# deleting a live session's row is irreversible, so a missing registry entry is only half the
# evidence: this record is the other half. A machine nothing has probed inside the grace window is
# gone; one probed recently is a registry gap and its rows wait.
def machine_probe_last_seen_blocking(pool: ConnectionPool, machine: str) -> datetime | None:
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT last_probe_at FROM machine_probe WHERE machine_name = %s", (machine,))
        row = cur.fetchone()
        return row[0] if row else None


# meiva:note
# The live session ids a machine's runner lists for `agent_id`, or None when the answer proves
# nothing.
#
# An unreachable host, a failed op, a dispatch past `deadline_s` or a malformed answer defers the
# group — the session may still live. A machine missing from the machines registry is not settled
# here: `ClusterOpTargetAbsent` travels to the caller, which decides it with the machine's probe
# record. The probe is authoritative when it answers at all: the host enumerates its session backend
# and raises rather than reporting a failed listing as an empty one.
async def dispatch_shell_probe(
    rpc: cluster_rpc.RpcClient, db: Database, machine: str, agent_id: int, *, deadline_s: float
) -> frozenset[int] | None:
    try:
        answer = await _dispatch_shell_op(
            rpc, db, machine, "shell_probe", {"agent_id": agent_id}, deadline_s=deadline_s
        )
    except cluster_rpc.ClusterOpTargetAbsent:
        raise
    except (cluster_rpc.ClusterOpUnreachable, cluster_rpc.ClusterOpFailed, TimeoutError) as exc:
        _log.warning(
            "[ttl-reaper] stale sweep of agent %s on %r deferred: %r", agent_id, machine, exc
        )
        return None
    live = stale_plan.probe_session_ids(answer)
    if live is None:
        _log.warning(
            "[ttl-reaper] shell_probe for agent %s on %r returned %r", agent_id, machine, answer
        )
    return live


# meiva:note
# Drop one tracking row — but only the row this sweep judged. `expires_at` and `created_at` are part
# of the predicate, so a row renewed, re-created for a new session that reused the id, or otherwise
# rewritten since the select is left alone; the loser of that race keeps its deadline.
def delete_stale_row(pool: ConnectionPool, row: ShellRow) -> bool:
    with write_transaction(pool) as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM agent_shell_ttls WHERE agent_id = %s AND session_id = %s "
            "AND expires_at = %s AND created_at = %s",
            (row.agent_id, row.session_id, row.expires_at, row.created_at),
        )
        return cur.rowcount == 1


# meiva:note
# The sweep's one record of a row it dropped: the row itself is gone, so its identity has to travel
# with the event — agent, session, machine, the `created_at` / `expires_at` the delete matched on,
# and `evidence` (`session_gone` for a listing that did not name the session, `machine_absent` for a
# machine terminalized as gone). Without these the drop cannot be reconstructed from the stream.
def emit_stale_dropped(row: ShellRow, *, machine: str, evidence: str) -> None:
    telemetry.emit(
        "log",
        "shell_ttl_stale_dropped",
        level="info",
        agent_id=row.agent_id,
        attributes={
            "agent_id": row.agent_id,
            "session_id": row.session_id,
            "machine": machine,
            "created_at": row.created_at.isoformat(),
            "expires_at": row.expires_at.isoformat(),
            "evidence": evidence,
        },
    )


# meiva:note
# Drop the tracking rows of sessions that no longer exist on their home machine.
#
# One `shell_probe` per (machine, agent), never one per row; machines run concurrently and the
# agents of one machine in order, up to the first probe that gets no answer. One batch of rows per
# sweep bounds the pass, so a backlog drains over several sweeps instead of inside one long
# transaction, and the sweep ends with one summary line stating what it saw and did. All DB work
# runs via to_thread: the event loop never blocks on psycopg.
async def reap_stale_shells(
    pool: ConnectionPool,
    db: Database,
    progress: LoopProgress,
    config: TtlReaperConfig,
    rpc: cluster_rpc.RpcClient,
    *,
    scan: KeysetScan[ShellKey] | None = None,
    limit: int = PASS_BATCH,
) -> list[tuple[int, int]]:
    scan = scan if scan is not None else KeysetScan[ShellKey]()
    rows = await asyncio.to_thread(stale_shell_rows_blocking, pool, scan, limit)
    plan = stale_plan.plan_stale(rows)
    candidates = sum(len(agent.rows) for probes in plan.machines for agent in probes.agents)
    pairs = sum(len(probes.agents) for probes in plan.machines)
    dropped: list[tuple[int, int]] = []
    answered = 0
    deferred = 0
    absent = 0

    async def drop(row: ShellRow, machine: str, evidence: str) -> None:
        with isolated_item(
            "ttl-stale", f"agent {row.agent_id} shell {row.session_id}", on_skip=scan.skip
        ):
            if await asyncio.to_thread(delete_stale_row, pool, row):
                dropped.append((row.agent_id, row.session_id))
                emit_stale_dropped(row, machine=machine, evidence=evidence)

    async def sweep_machine(probes: stale_plan.MachineProbes) -> None:
        nonlocal answered, deferred, absent
        try:
            for index, agent in enumerate(probes.agents):
                live = await dispatch_shell_probe(
                    rpc,
                    db,
                    probes.machine,
                    agent.agent_id,
                    deadline_s=config.shell_kill_deadline_s,
                )
                if live is None:
                    # meiva:note
                    # The host did not answer for one agent, so it will not answer for the next one
                    # in this sweep either: its remaining rows wait instead of repeating the
                    # failure.
                    deferred += len(probes.agents) - index
                    return
                answered += 1
                for row in stale_plan.stale_rows(agent.rows, live):
                    await drop(row, probes.machine, "session_gone")
        except cluster_rpc.ClusterOpTargetAbsent:
            last_seen = await asyncio.to_thread(
                machine_probe_last_seen_blocking, pool, probes.machine
            )
            rows = sum(len(agent.rows) for agent in probes.agents)
            if not stale_plan.absence_is_terminal(
                last_seen, now=config.clock.now(), grace=STALE_ROW_GRACE
            ):
                deferred += len(probes.agents)
                _log.warning(
                    "[ttl-reaper] stale sweep: machine %r is missing from the registry but was "
                    "probed at %s — keeping its %d row(s) of %d agent(s)",
                    probes.machine,
                    last_seen,
                    rows,
                    len(probes.agents),
                )
                return
            absent += 1
            _log.warning(
                "[ttl-reaper] stale sweep: machine_absent machine=%s rows=%d agents=%d "
                "last_probe=%s",
                probes.machine,
                rows,
                len(probes.agents),
                last_seen if last_seen is not None else "never",
            )
            for agent in probes.agents:
                for row in agent.rows:
                    await drop(row, probes.machine, "machine_absent")

    await round_loop.fan_out(
        [functools.partial(sweep_machine, probes) for probes in plan.machines],
        concurrency=_MACHINE_CONCURRENCY,
        progress=progress,
    )
    _log.info(
        "[ttl-reaper] stale sweep: candidates=%d pairs=%d dropped=%d deferred=%d machine_absent=%d",
        candidates,
        pairs,
        len(dropped),
        deferred,
        absent,
    )
    scan.oldest_pending_age_seconds = await asyncio.to_thread(
        _oldest_absent_shell_age, pool, config.clock.now()
    )
    scan.advance([(row.agent_id, row.session_id) for row in rows], limit)
    return dropped
