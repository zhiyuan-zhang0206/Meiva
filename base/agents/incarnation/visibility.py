# meiva:link gateway/agents/docs/agents-router/router-spawn.md

import psycopg

from base.db.rows import IdRow, query_one


def has_visibility_column(conn: psycopg.Connection) -> bool:
    return (
        query_one(
            conn,
            IdRow,
            "SELECT 1 AS id FROM pg_attribute WHERE attrelid = 'public.agents_meta'::regclass "
            "AND attname = 'display_to_user' AND NOT attisdropped",
        )
        is not None
    )


def hide_at_birth(conn: psycopg.Connection, agent_id: int) -> None:
    if has_visibility_column(conn):
        _ = conn.execute(
            "UPDATE agents_meta SET display_to_user = FALSE WHERE id = %s", (agent_id,)
        )


def promote_on_human_contact(conn: psycopg.Connection, agent_id: int) -> bool:
    if not has_visibility_column(conn):
        return False
    return (
        conn.execute(
            "UPDATE agents_meta SET display_to_user = TRUE WHERE id = %s AND NOT display_to_user",
            (agent_id,),
        ).rowcount
        == 1
    )
