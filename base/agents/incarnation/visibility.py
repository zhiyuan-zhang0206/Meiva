# meiva:link gateway/agents/docs/agents-router/router-spawn.md

from typing import LiteralString

import psycopg

from base.db.protocols import AsyncConnectionLike

_SET_VISIBILITY = (
    "UPDATE agents_meta SET display_to_user = %s WHERE id = %s AND display_to_user <> %s"
)


def set_visibility(conn: psycopg.Connection, agent_id: int, *, visible: bool) -> bool:
    # meiva:link gateway/agents/docs/agents-router/router-spawn.md
    return conn.execute(_SET_VISIBILITY, (visible, agent_id, visible)).rowcount == 1


async def set_visibility_async(conn: AsyncConnectionLike, agent_id: int, *, visible: bool) -> bool:
    result = await conn.execute(_SET_VISIBILITY, (visible, agent_id, visible))
    return result.rowcount == 1


def hide_at_birth(conn: psycopg.Connection, agent_id: int) -> None:
    _ = set_visibility(conn, agent_id, visible=False)


def promote_on_human_contact(conn: psycopg.Connection, agent_id: int) -> bool:
    return set_visibility(conn, agent_id, visible=True)


def agent_visibility_sql() -> LiteralString:
    return "a.display_to_user"
