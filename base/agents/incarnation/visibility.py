# meiva:link gateway/agents/docs/agents-router/router-spawn.md

from typing import LiteralString

import psycopg

from base.db.protocols import AsyncConnectionLike
from base.db.rows import IdRow, query_one

_HAS_VISIBILITY = (
    "SELECT 1 AS id FROM pg_attribute WHERE attrelid = 'public.agents_meta'::regclass "
    "AND attname = 'display_to_user' AND NOT attisdropped"
)
_SET_VISIBILITY = (
    "UPDATE agents_meta SET display_to_user = %s WHERE id = %s AND display_to_user <> %s"
)


def has_visibility_column(conn: psycopg.Connection) -> bool:
    return query_one(conn, IdRow, _HAS_VISIBILITY) is not None


def set_visibility(conn: psycopg.Connection, agent_id: int, *, visible: bool) -> bool | None:
    # meiva:link gateway/agents/docs/agents-router/router-spawn.md
    if not has_visibility_column(conn):
        return None
    return conn.execute(_SET_VISIBILITY, (visible, agent_id, visible)).rowcount == 1


async def set_visibility_async(
    conn: AsyncConnectionLike, agent_id: int, *, visible: bool
) -> bool | None:
    if await (await conn.execute(_HAS_VISIBILITY)).fetchone() is None:
        return None
    result = await conn.execute(_SET_VISIBILITY, (visible, agent_id, visible))
    return result.rowcount == 1


def hide_at_birth(conn: psycopg.Connection, agent_id: int) -> None:
    _ = set_visibility(conn, agent_id, visible=False)


def promote_on_human_contact(conn: psycopg.Connection, agent_id: int) -> bool:
    return set_visibility(conn, agent_id, visible=True) is True


def normalize_legacy_status(conn: psycopg.Connection, agent_id: int) -> bool:
    old = query_one(
        conn,
        IdRow,
        "SELECT id FROM agents_meta WHERE id = %s AND status = 'terminated' FOR UPDATE",
        (agent_id,),
    )
    if old is None or _transfer_holds_status(conn, agent_id):
        return False
    if has_visibility_column(conn):
        _ = conn.execute(
            "UPDATE agents_meta SET status = 'idling', display_to_user = FALSE WHERE id = %s",
            (agent_id,),
        )
    else:
        _ = conn.execute("UPDATE agents_meta SET status = 'idling' WHERE id = %s", (agent_id,))
    return True


def _transfer_holds_status(conn: psycopg.Connection, agent_id: int) -> bool:
    relation = conn.execute("SELECT to_regclass('public.runtime_transfer_results')").fetchone()
    if relation == (None,):
        return False
    return (
        query_one(
            conn,
            IdRow,
            "SELECT a.id FROM agents_meta a JOIN runtime_transfer_results r ON r.agent_id = a.id "
            "WHERE a.id = %s AND ((r.state = 'PREPARED' AND r.source_revision = a.transfer_revision) "
            "OR (r.transfer_id = a.workspace_generation AND NOT r.launched))",
            (agent_id,),
        )
        is not None
    )


def agent_visibility_sql(conn: psycopg.Connection) -> LiteralString:
    if has_visibility_column(conn):
        return "(a.display_to_user AND a.status <> 'terminated')"
    return "(a.status <> 'terminated')"
