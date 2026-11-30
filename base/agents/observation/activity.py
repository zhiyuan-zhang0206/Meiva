# meiva:link gateway/inspect/docs/inspect.md

from datetime import datetime

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from pydantic import BaseModel, NonNegativeInt

from base.agents.incarnation.visibility import has_visibility_column
from base.api_contracts.agent_contract import AgentStatus, Harness
from base.db.rows import query_all

type ShellCounts = dict[str, dict[int, int]]

_RECENT_IDLE_WORKERS = 20

_ACTIVITY = sql.SQL("""
    shell_inventory AS (SELECT %s::jsonb AS machines),
    shell_counts AS MATERIALIZED (
        SELECT a.id, observed.value::bigint AS count
        FROM shell_inventory inventory
        CROSS JOIN LATERAL jsonb_each(inventory.machines) machines
        CROSS JOIN LATERAL jsonb_each_text(machines.value) observed
        JOIN agents_meta a ON a.id = observed.key::bigint AND a.machine = machines.key
        WHERE observed.value::bigint > 0
    ), hidden_workers AS MATERIALIZED (
        SELECT a.id, a.status, COALESCE(shells.count, 0) AS active_shells_count,
            COALESCE(a.fork_source_agent_id,
                CASE WHEN a.spawner ~ '^agent:[0-9]{{1,19}}$'
                    THEN CASE WHEN substring(a.spawner FROM 7)::numeric <= 9223372036854775807
                        THEN substring(a.spawner FROM 7)::bigint END END) AS parent_id
        FROM agents_meta a
        LEFT JOIN shell_counts shells ON shells.id = a.id
        WHERE a.status <> 'terminated' AND NOT {visibility}
    ), active_hidden AS (
        SELECT id, parent_id FROM hidden_workers
        WHERE status = 'running' OR active_shells_count > 0
        UNION
        SELECT parent.id, parent.parent_id
        FROM active_hidden child JOIN hidden_workers parent ON parent.id = child.parent_id
    ), worker_counts AS (
        SELECT parent_id, COUNT(*) AS count FROM active_hidden GROUP BY parent_id
    )
""")


class MeivaWorker(BaseModel):
    id: int
    label: str | None
    status: AgentStatus
    harness: Harness
    last_active_at: datetime
    active: bool
    active_shells_count: NonNegativeInt
    active_workers_count: NonNegativeInt


def activity_ctes(visibility: sql.SQL) -> sql.Composed:
    return _ACTIVITY.format(visibility=visibility)


def read_meiva_workers(
    conn: psycopg.Connection, agent_id: int, *, shell_counts: ShellCounts
) -> list[MeivaWorker]:
    if not has_visibility_column(conn):
        return []
    statement = sql.SQL("""
        WITH RECURSIVE {activity}, children AS (
            SELECT a.id, t.label, a.status, m.harness,
                COALESCE(m.last_active_at, m.spawned_at) AS last_active_at,
                a.active_shells_count, COALESCE(counts.count, 0) AS active_workers_count,
                active.id IS NOT NULL AS active
            FROM hidden_workers a
            JOIN agents t ON t.id = a.id
            JOIN agents_meta m ON m.id = a.id
            LEFT JOIN active_hidden active ON active.id = a.id
            LEFT JOIN worker_counts counts ON counts.parent_id = a.id
            WHERE a.parent_id = %s
        ), recent_idle AS (
            SELECT * FROM children WHERE NOT active ORDER BY last_active_at DESC, id DESC LIMIT %s
        )
        SELECT * FROM children WHERE active
        UNION ALL SELECT * FROM recent_idle
        ORDER BY active DESC, last_active_at DESC, id DESC
    """).format(activity=activity_ctes(sql.SQL("a.display_to_user")))
    return query_all(
        conn, MeivaWorker, statement, (Jsonb(shell_counts), agent_id, _RECENT_IDLE_WORKERS)
    )
