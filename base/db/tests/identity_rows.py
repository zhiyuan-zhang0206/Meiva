# meiva:link base/db/docs/test-database-safety.md

import psycopg
from psycopg.rows import class_row

from base.db import fetch_one
from base.db.rows import IdRow


def create_agent(conn: psycopg.Connection) -> int:
    with conn.cursor(row_factory=class_row(IdRow)) as cur:
        _ = cur.execute("INSERT INTO agents DEFAULT VALUES RETURNING id")
        agent_id = fetch_one(cur, "insert test agent identity").id
    conn.commit()
    return agent_id
