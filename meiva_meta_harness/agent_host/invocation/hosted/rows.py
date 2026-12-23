"""Which Agents this host has, as its registry records them."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from base.host.boundary.untyped import object_of


class Runner(StrEnum):
    """Who runs an Agent's turns."""

    HOST = "host"
    """This host runs its harness."""
    BRIDGE = "bridge"
    """The user's own Claude Code, Codex or Antigravity session, attached through the Bridge."""
    CLOUD = "cloud"
    """A cloud client, attached through the remote MCP endpoint."""


@dataclass(frozen=True, slots=True)
class Hosted:
    """One registry row: whether the Agent is active and who runs it."""

    active: bool
    runner: Runner
    moving_to: str | None = None
    """The Host of a committed move that is not finished."""


def read_hosted(conn: sqlite3.Connection, agents: Iterable[UUID]) -> dict[UUID, Hosted]:
    """The listed Agents this host has; an Agent on no row here is absent."""
    found: dict[UUID, Hosted] = {}
    for agent in agents:
        row = object_of(
            conn.execute(
                "SELECT json_extract(entry_json, '$.activate'), runner, "
                "json_extract(entry_json, '$.moving.target') FROM host_agent_registry "
                "WHERE agent_uuid = ?",
                (str(agent),),
            ).fetchone
        )
        match row:
            case None:
                continue
            case (0 | 1, str() as runner, str() | None as moving_to):
                found[agent] = Hosted(row == (1, runner, moving_to), Runner(runner), moving_to)
            case _:
                raise ValueError(f"registry row of agent {agent} is malformed")
    return found
