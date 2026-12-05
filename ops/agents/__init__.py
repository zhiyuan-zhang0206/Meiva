"""Agent status and placement lookups."""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from base.api_contracts.agent_contract import AgentNotFound, AgentStatus
from base.db import Database
from base.db.rows import query_one


# meiva:note
# The home machine column of an `agents_meta` row.
@dataclass(frozen=True)
class _MachineRow:
    machine: str


def get_agent_status(db: Database, agent_id: int) -> AgentStatus:
    """Look up the agent's current status.

    Raises:
        AgentNotFound: agent_id does not exist in agents_meta.
    """
    with db.connect() as conn:
        return read_agent_status(conn, agent_id)


def read_agent_status(conn: psycopg.Connection, agent_id: int) -> AgentStatus:
    with conn.cursor() as cur:
        _ = cur.execute("SELECT status FROM agents_meta WHERE id = %s", (agent_id,))
        row = cur.fetchone()
    if row is None:
        raise AgentNotFound(f"agent {agent_id} does not exist")
    return AgentStatus(row[0])


def get_agent_machine(db: Database, agent_id: int) -> str:
    """Look up the agent's home machine (`agents_meta.machine`) — the host its
    process must run on (the boot placement gate rejects any other host).

    Raises:
        AgentNotFound: agent_id does not exist in agents_meta.
    """
    with db.connect() as conn:
        row = query_one(
            conn, _MachineRow, "SELECT machine FROM agents_meta WHERE id = %s", (agent_id,)
        )
    if row is None:
        raise AgentNotFound(f"agent {agent_id} does not exist")
    return row.machine
