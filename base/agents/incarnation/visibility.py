# meiva:link gateway/agents/docs/agents-router/router-spawn.md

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
