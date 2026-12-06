# meiva:link base/agents/inbox/README.md

import psycopg


def agent_exists(conn: psycopg.Connection, agent_id: int) -> bool:
    with conn.cursor() as cur:
        _ = cur.execute("SELECT 1 FROM agents WHERE id = %s", (agent_id,))
        return cur.fetchone() is not None
