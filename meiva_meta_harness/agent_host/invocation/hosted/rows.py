"""Which Agents this host has, as its registry records them."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.host.boundary.untyped import object_of


class Runner(StrEnum):
    """Who runs an Agent's turns."""

    HOST = "host"
    """This host runs its harness."""
    BRIDGE = "bridge"
    """The user's own Claude Code, Codex or Antigravity session, attached through the Bridge."""
    CLOUD = "cloud"
    """A cloud client, attached through the remote MCP endpoint."""


ENTRY_HARNESS: Final = Harness.CLAUDE_CODE
"""The harness of a registry entry that names none."""


@dataclass(frozen=True, slots=True)
class Hosted:
    """One registry row: whether the Agent is active, who runs it and on which harness."""

    active: bool
    runner: Runner
    harness: Harness
    """The one it was born on; the user may have switched it since."""
    moving_to: str | None = None
    """The Host of a committed move that is not finished."""


def read_hosted(conn: sqlite3.Connection, agents: Iterable[UUID]) -> dict[UUID, Hosted]:
    """The listed Agents this host has; an Agent on no row here is absent."""
    found: dict[UUID, Hosted] = {}
    for agent in agents:
        row = object_of(
            conn.execute(
                "SELECT json_extract(entry_json, '$.activate'), runner, "
                "json_extract(entry_json, '$.harness'), "
                "json_extract(entry_json, '$.moving.target') FROM host_agent_registry "
                "WHERE agent_uuid = ?",
                (str(agent),),
            ).fetchone
        )
        match row:
            case None:
                continue
            case (
                0 | 1,
                str() as runner,
                str() | None as harness,
                str() | None as moving_to,
            ):
                found[agent] = Hosted(
                    row == (1, runner, harness, moving_to),
                    Runner(runner),
                    ENTRY_HARNESS if harness is None else Harness(harness),
                    moving_to,
                )
            case _:
                raise ValueError(f"registry row of agent {agent} is malformed")
    return found


def read_alias(conn: sqlite3.Connection, agent: UUID) -> int | None:
    """The settled fleet alias of an Agent of any Host, from this host's copy of the table."""
    row = object_of(
        conn.execute(
            "SELECT alias FROM fleet_aliases WHERE agent_uuid = ? AND claim IS NULL",
            (str(agent),),
        ).fetchone
    )
    match row:
        case None:
            return None
        case (int() as alias,):
            return alias
        case _:
            raise ValueError(f"fleet alias row of agent {agent} is malformed")


def read_links(conn: sqlite3.Connection) -> tuple[dict[UUID, UUID], dict[UUID, UUID]]:
    """Every registered Agent's birth parent, and the one the user put it under."""
    birth: dict[UUID, UUID] = {}
    nested: dict[UUID, UUID] = {}
    rows: list[object] = conn.execute(
        "SELECT agent_uuid, json_extract(entry_json, '$.parent'), "
        "json_extract(entry_json, '$.nested_under') FROM host_agent_registry"
    ).fetchall()
    for row in rows:
        match row:
            case (str() as agent, str() | None as parent, str() | None as nested_under):
                if parent is not None:
                    birth[UUID(agent)] = UUID(parent)
                if nested_under is not None:
                    nested[UUID(agent)] = UUID(nested_under)
            case _:
                raise ValueError("host agent registry holds a malformed row")
    return birth, nested
