"""Consume abandoned inbox claims and pending legacy recovery markers."""

from psycopg_pool import ConnectionPool

from base.db.transaction import write_transaction


def dead_letter_stale_claimed(
    pool: ConnectionPool,
    threshold_s: float,
) -> int:
    """Consume stale claims left by idle owners.

    Interrupted claims are never returned to pending. Running owners are untouched.
    """
    with write_transaction(pool) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE inbound_messages m SET status = 'done' "
            "FROM agents_meta am "
            "WHERE m.agent_id = am.id "
            "  AND m.status = 'claimed' AND m.kind IN ('chat', 'system_note', 'heartbeat') "
            "  AND am.status IN ('idling', 'terminated') "
            "  AND m.claimed_at < now() - make_interval(secs => %s)",
            (threshold_s,),
        )
        return cur.rowcount


def dead_letter_stale_pending_resurrects(pool: ConnectionPool, threshold_s: float) -> int:
    """Dead-letter pending resurrect rows whose consumer never reached claim.

    A stale lifecycle row records an abandoned wake. Retaining it cannot
    recover the turn and later floods the agent with redundant markers, so age
    alone decides cleanup regardless of the current agent lifecycle state.
    """
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE inbound_messages m SET status = 'done', claimed_at = now() "
            "WHERE m.status = 'pending' AND m.kind = 'resurrect' "
            "  AND m.created_at < now() - make_interval(secs => %s)",
            (threshold_s,),
        )
        return cur.rowcount
