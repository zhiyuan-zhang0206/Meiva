# meiva:link meiva_meta_harness/domain/peer_contract/docs/peer-contract.md
"""Read an agent's host from the host registry."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

from base.host.boundary.untyped import object_of


@dataclass(frozen=True, slots=True)
class Hosting:
    """One registry row's answer: the agent's host and whether the registry runs it."""

    host_node: str | None
    active: bool


def read_hosting(conn: sqlite3.Connection, agents: Iterable[UUID]) -> dict[UUID, Hosting]:
    """The registry's host of each listed agent; an agent the registry does not hold is absent."""
    found: dict[UUID, Hosting] = {}
    for agent in agents:
        row = object_of(
            conn.execute(
                "SELECT host_node, status FROM host_agent_registry WHERE agent_uuid = ?",
                (str(agent),),
            ).fetchone
        )
        match row:
            case None:
                continue
            case ((str() | None) as host_node, str() as status):
                found[agent] = Hosting(host_node, status == "active")
            case _:
                raise ValueError(f"registry row of agent {agent} is malformed")
    return found
