"""Which Agents this host has, as its registry records them."""

import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.runtime.agent.agent_contract import Harness
from base.host.boundary.untyped import object_of


class Runner(StrEnum):
    """Who runs an Agent's turns."""

    HOST = "host"
    """This host runs its harness."""
    BRIDGE = "bridge"
    """The user's own Claude Code, Codex or Antigravity session, attached through the Bridge."""
    CLOUD = "cloud"
    """A cloud client, attached through the remote MCP endpoint."""


_ROWS: Final[TypeAdapter[list[object]]] = TypeAdapter(list[object])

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


def _rows(cursor: sqlite3.Cursor) -> list[object]:
    """The rows of a query that returns them as one JSON array."""
    match object_of(cursor.fetchone):
        case (str() as text,):
            return _ROWS.validate_json(text)
        case _:
            raise ValueError("host agent registry returned no array")


def read_hosted(conn: sqlite3.Connection, agents: Iterable[UUID]) -> dict[UUID, Hosted]:
    """The listed Agents this host has; an Agent on no row here is absent."""
    # One row for all: every row that SQLite returns waits for the interpreter lock again.
    found: dict[UUID, Hosted] = {}
    wanted = {str(agent): agent for agent in agents}
    rows = _rows(
        conn.execute(
            "SELECT json_group_array(json_array(agent_uuid, json_extract(entry_json, '$.activate'), "
            "runner, json_extract(entry_json, '$.harness'), "
            "json_extract(entry_json, '$.moving.target'))) FROM host_agent_registry "
            "WHERE agent_uuid IN (SELECT value FROM json_each(?))",
            (json.dumps(list(wanted)),),
        )
    )
    for values in rows:
        match values:
            case [
                str() as ident,
                int() as activate,
                str() as runner,
                str() | None as harness,
                str() | None as moving_to,
            ] if activate in (0, 1):
                found[wanted[ident]] = Hosted(
                    activate == 1,
                    Runner(runner),
                    ENTRY_HARNESS if harness is None else Harness(harness),
                    moving_to,
                )
            case _:
                raise ValueError("host agent registry holds a malformed row")
    return found


def read_alias(conn: sqlite3.Connection, agent: str) -> int | None:
    """The settled fleet alias of an Agent of any Host, from this host's copy of the table."""
    row = object_of(
        conn.execute(
            "SELECT alias FROM fleet_aliases WHERE agent_uuid = ? AND claim IS NULL",
            (agent,),
        ).fetchone
    )
    match row:
        case None:
            return None
        case (int() as alias,):
            return alias
        case _:
            raise ValueError(f"fleet alias row of agent {agent} is malformed")


@dataclass(frozen=True, slots=True)
class RegisteredAgent:
    """One registry row: who created the Agent, the one the user put it under, and its workspace."""

    parent: UUID | None
    nested_under: UUID | None
    workspace: Path | None


def read_registered(conn: sqlite3.Connection) -> dict[UUID, RegisteredAgent]:
    """Every Agent this Host has a registry row for, with its links and workspace."""
    rows = _rows(
        conn.execute(
            "SELECT json_group_array(json_array(agent_uuid, json_extract(entry_json, '$.parent'), "
            "json_extract(entry_json, '$.nested_under'), "
            "json_extract(entry_json, '$.workspace'))) FROM host_agent_registry"
        )
    )
    found: dict[UUID, RegisteredAgent] = {}
    for row in rows:
        match row:
            case [
                str() as agent,
                str() | None as parent,
                str() | None as nested_under,
                str() | None as workspace,
            ]:
                found[UUID(agent)] = RegisteredAgent(
                    None if parent is None else UUID(parent),
                    None if nested_under is None else UUID(nested_under),
                    None if workspace is None else Path(workspace),
                )
            case _:
                raise ValueError("host agent registry holds a malformed row")
    return found


def read_links(conn: sqlite3.Connection) -> tuple[dict[UUID, UUID], dict[UUID, UUID]]:
    """Every registered Agent's birth parent, and the one the user put it under."""
    registered = read_registered(conn)
    birth = {agent: row.parent for agent, row in registered.items() if row.parent is not None}
    nested = {
        agent: row.nested_under for agent, row in registered.items() if row.nested_under is not None
    }
    return birth, nested


def read_roster_registry(
    conn: sqlite3.Connection,
) -> tuple[dict[UUID, Hosted], dict[UUID, UUID], dict[UUID, UUID]]:
    """Every registered Agent's hosting state and links in one query."""
    rows = _rows(
        conn.execute(
            "SELECT json_group_array(json_array(agent_uuid, json_extract(entry_json, '$.activate'), "
            "runner, json_extract(entry_json, '$.harness'), "
            "json_extract(entry_json, '$.moving.target'), "
            "json_extract(entry_json, '$.parent'), "
            "json_extract(entry_json, '$.nested_under'))) FROM host_agent_registry"
        )
    )
    hosted: dict[UUID, Hosted] = {}
    birth: dict[UUID, UUID] = {}
    nested: dict[UUID, UUID] = {}
    for values in rows:
        match values:
            case [
                str() as ident,
                int() as activate,
                str() as runner,
                str() | None as harness,
                str() | None as moving_to,
                str() | None as parent,
                str() | None as nested_under,
            ] if activate in (0, 1):
                agent = UUID(ident)
                hosted[agent] = Hosted(
                    activate == 1,
                    Runner(runner),
                    ENTRY_HARNESS if harness is None else Harness(harness),
                    moving_to,
                )
                if parent is not None:
                    birth[agent] = UUID(parent)
                if nested_under is not None:
                    nested[agent] = UUID(nested_under)
            case _:
                raise ValueError("host agent registry holds a malformed row")
    return hosted, birth, nested


type RosterFlags = tuple[bool, bool]
"""`(user_shown, has_enabled_schedule)` mirrored sparsely from each `agent.db`."""


def read_roster_flags(conn: sqlite3.Connection) -> dict[UUID, RosterFlags]:
    """Every Agent with `user_shown=1` or `has_enabled_schedule=1` in `host.db`."""
    rows = _rows(
        conn.execute(
            "SELECT json_group_array(json_array(agent_uuid, user_shown, has_enabled_schedule)) "
            "FROM host_agent_roster_flags"
        )
    )
    found: dict[UUID, RosterFlags] = {}
    for values in rows:
        match values:
            case [str() as ident, int() as user_shown, int() as has_sched] if user_shown in (
                0,
                1,
            ) and has_sched in (0, 1):
                if user_shown or has_sched:
                    found[UUID(ident)] = (user_shown == 1, has_sched == 1)
            case _:
                raise ValueError("host agent roster flags table holds a malformed row")
    return found


def write_roster_flags(conn: sqlite3.Connection, agent: UUID, flags: RosterFlags) -> None:
    """Persist one Agent's sparse `(user_shown, has_enabled_schedule)` summary row."""
    user_shown, has_sched = flags
    if not user_shown and not has_sched:
        _ = conn.execute(
            "DELETE FROM host_agent_roster_flags WHERE agent_uuid = ?",
            (str(agent),),
        )
        return
    _ = conn.execute(
        "INSERT INTO host_agent_roster_flags (agent_uuid, user_shown, has_enabled_schedule) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(agent_uuid) DO UPDATE SET "
        "user_shown = excluded.user_shown, "
        "has_enabled_schedule = excluded.has_enabled_schedule",
        (str(agent), int(user_shown), int(has_sched)),
    )


def reconcile_roster_flags(conn: sqlite3.Connection, observed: Mapping[UUID, RosterFlags]) -> None:
    """Replace `host_agent_roster_flags` entries for `observed` Agents when they differ."""
    existing = read_roster_flags(conn)
    for agent, flags in observed.items():
        if existing.get(agent, (False, False)) != flags:
            write_roster_flags(conn, agent, flags)
