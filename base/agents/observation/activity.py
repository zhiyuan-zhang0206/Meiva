# meiva:link gateway/inspect/docs/inspect.md


from psycopg import sql

type ShellCounts = dict[str, dict[int, int]]

_ACTIVITY = sql.SQL("""
    shell_inventory AS (SELECT %s::jsonb AS machines),
    shell_counts AS MATERIALIZED (
        SELECT a.id, observed.value::bigint AS count
        FROM shell_inventory inventory
        CROSS JOIN LATERAL jsonb_each(inventory.machines) machines
        CROSS JOIN LATERAL jsonb_each_text(machines.value) observed
        JOIN agents_meta a ON a.id = observed.key::bigint AND a.machine = machines.key
        WHERE observed.value::bigint > 0
    ), workers AS MATERIALIZED (
        SELECT a.id, a.status, COALESCE(shells.count, 0) AS active_shells_count,
            COALESCE(a.fork_source_agent_id,
                CASE WHEN a.spawner ~ '^agent:[0-9]{1,19}$'
                    THEN CASE WHEN substring(a.spawner FROM 7)::numeric <= 9223372036854775807
                        THEN substring(a.spawner FROM 7)::bigint END END) AS parent_id
        FROM agents_meta a
        LEFT JOIN shell_counts shells ON shells.id = a.id
    ), active_workers AS (
        SELECT id, parent_id FROM workers
        WHERE status = 'running' OR active_shells_count > 0
        UNION
        SELECT parent.id, parent.parent_id
        FROM active_workers child JOIN workers parent ON parent.id = child.parent_id
    ), worker_counts AS (
        SELECT parent_id, COUNT(*) AS count FROM active_workers GROUP BY parent_id
    )
""")


def activity_ctes() -> sql.SQL:
    return _ACTIVITY
