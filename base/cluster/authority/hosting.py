# meiva:link base/cluster/docs/peer-contract.md
"""Read an agent's host from the host registry."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from base.host.boundary.untyped import object_of

_TABLE: Final = "host_agent_registry"


@dataclass(frozen=True, slots=True)
class Hosting:
    """One registry row's answer: the agent's host and whether the registry runs it."""

    host_node: str | None
    active: bool


def read_hosting(conn: sqlite3.Connection, agents: Iterable[UUID]) -> dict[UUID, Hosting]:
    """The registry's host of each listed agent; an agent the registry does not hold is absent."""
    if not _has_table(conn, _TABLE):
        return {}
    found: dict[UUID, Hosting] = {}
    for agent in agents:
        row = object_of(
            conn.execute(
                f"SELECT host_node, status FROM {_TABLE} WHERE agent_uuid = ?",  # noqa: S608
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


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        object_of(
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
            ).fetchone
        )
        is not None
    )
