"""Consume abandoned inbox claims."""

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
            "  AND am.status = 'idling' "
            "  AND m.claimed_at < now() - make_interval(secs => %s)",
            (threshold_s,),
        )
        return cur.rowcount
