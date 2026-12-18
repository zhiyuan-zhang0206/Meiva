# meiva:link base/cluster/docs/peer-contract.md
"""The agent's host: `host_agent_registry.host_node` in `state/host.db`.

A host routes an agent, and writes it, by this one registry field: the agent is home here when
`host_node` names this node. It replaces the signed placement chain each `agent.db` carries
(docs/decisions/runtime/2026-12-18-target-process-topology.md, section 8). This is the expand
release: the column is nullable, because a host that rolls back inserts rows without it, and every
boot fills the rows that lack it (`backfill_host_nodes`). The chain is still written and is legacy
evidence only; the host refuses to boot over a chain it cannot read as generation 0
(`preflight_agent_databases`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of, object_sequence

_TABLE: Final = "host_agent_registry"
_ROUTE: Final = "route"
_ROWS = TypeAdapter(list[tuple[str, str, str, str | None]])


class HostNodePreflightError(RuntimeError):
    """The host cannot boot: an agent database records a placement this release cannot read."""

    def __init__(self, agent: str, database: Path, problem: str) -> None:
        self.agent = agent
        self.database = database
        super().__init__(f"agent {agent} ({database}): {problem}")


@dataclass(frozen=True, slots=True)
class Hosting:
    """One registry row's answer: the agent's host and whether the registry runs it."""

    host_node: str | None
    active: bool


@dataclass(frozen=True, slots=True)
class RegistryHosting:
    agent: str
    kind: str
    host_node: str | None


def ensure_host_node_column(conn: sqlite3.Connection) -> None:
    """Add the nullable `host_node` column to a registry an older release created."""
    if not _has_host_node(conn):
        _ = conn.execute(f"ALTER TABLE {_TABLE} ADD COLUMN host_node TEXT")


def read_hosting(conn: sqlite3.Connection, agents: Iterable[UUID]) -> dict[UUID, Hosting]:
    """The registry's host of each listed agent; an agent the registry does not hold is absent."""
    if not _has_table(conn, _TABLE):
        return {}
    host = "host_node" if _has_host_node(conn) else "NULL"
    found: dict[UUID, Hosting] = {}
    for agent in agents:
        row = object_of(
            conn.execute(
                f"SELECT {host}, status FROM {_TABLE} WHERE agent_uuid = ?",  # noqa: S608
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


def read_registry_hosting(conn: sqlite3.Connection) -> tuple[RegistryHosting, ...]:
    if not _has_table(conn, _TABLE):
        return ()
    host = "host_node" if _has_host_node(conn) else "NULL"
    rows = _ROWS.validate_python(
        object_sequence(
            conn.execute(
                f"SELECT agent_uuid, kind, status, {host} FROM {_TABLE} ORDER BY position"  # noqa: S608
            ).fetchall()
        ),
        strict=True,
    )
    return tuple(
        RegistryHosting(agent, kind, host_node) for agent, kind, _status, host_node in rows
    )


# meiva:note
# The boot check of the expand release. Every agent database must read as placement generation 0,
# and every route database must name its agent's host in a head link: those are the two facts the
# registry backfill copies. Nothing can produce another state (the handoff command is gone, a
# freeze has no caller and provisioning refuses a non-initial placement), so a database that holds
# one is damaged or comes from an unknown release; the host stops and names it instead of guessing.
def preflight_agent_databases(
    agents_dir: Path, route_agents: frozenset[str], *, timeout_s: float
) -> None:
    for database in sorted(agents_dir.glob("*/agent.db")):
        if database.resolve() != database:
            continue
        agent = database.parent.name
        with read_transaction(database, timeout_s=timeout_s) as conn:
            head, problem = _read_head(conn)
        if problem is not None:
            raise HostNodePreflightError(agent, database, problem)
        if agent in route_agents and head is None:
            raise HostNodePreflightError(
                agent, database, "the route database has no placement link naming its host"
            )


def preflight_host(host_db: Path, agents_dir: Path, *, timeout_s: float) -> None:
    """The boot check over every agent database, with the route rows of `host_db`'s registry."""
    routes: frozenset[str] = frozenset()
    if host_db.is_file():
        with read_transaction(host_db, timeout_s=timeout_s) as conn:
            routes = frozenset(
                row.agent for row in read_registry_hosting(conn) if row.kind == _ROUTE
            )
    preflight_agent_databases(agents_dir, routes, timeout_s=timeout_s)


def backfill_host_nodes(
    host_db: Path, agents_dir: Path, local_node: str, *, darwin: bool, timeout_s: float
) -> int:
    """Fill `host_node` where the registry lacks it; returns the rows written.

    A local agent (configured or managed) is hosted here. A route row takes the host named by the
    head link of its route `agent.db`. A row that already names a host keeps it, so a boot after
    the first writes nothing.
    """
    if not host_db.is_file():
        return 0
    with read_transaction(host_db, timeout_s=timeout_s) as conn:
        if not _has_table(conn, _TABLE) or (
            _has_host_node(conn) and all(row.host_node for row in read_registry_hosting(conn))
        ):
            return 0
    written = 0
    with write_transaction(host_db, darwin=darwin, timeout_s=timeout_s) as conn:
        ensure_host_node_column(conn)
        for row in read_registry_hosting(conn):
            if row.host_node is not None:
                continue
            host = (
                local_node if row.kind != _ROUTE else _route_head(agents_dir, row.agent, timeout_s)
            )
            _ = conn.execute(
                f"UPDATE {_TABLE} SET host_node = ? WHERE agent_uuid = ? AND host_node IS NULL",  # noqa: S608
                (host, row.agent),
            )
            written += 1
    return written


def _route_head(agents_dir: Path, agent: str, timeout_s: float) -> str:
    database = agents_dir / agent / "agent.db"
    if database.resolve() != database or not database.is_file():
        raise HostNodePreflightError(agent, database, "the route row has no route database")
    with read_transaction(database, timeout_s=timeout_s) as conn:
        head, problem = _read_head(conn)
    if problem is not None:
        raise HostNodePreflightError(agent, database, problem)
    if head is None:
        raise HostNodePreflightError(
            agent, database, "the route database has no placement link naming its host"
        )
    return head


def _read_head(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
    """The head link's host, and the reason the database cannot be read at generation 0."""
    head: str | None = None
    if _has_table(conn, "placement_link"):
        rows = object_sequence(
            conn.execute(
                "SELECT generation, host_node FROM placement_link ORDER BY generation"
            ).fetchall()
        )
        for row in rows:
            match row:
                case (0, str() as host):
                    head = host
                case (int() as generation, str()):
                    return None, f"placement generation {generation} is not 0"
                case _:
                    return None, "a placement link is malformed"
    if _has_table(conn, "host_authority"):
        row = object_of(
            conn.execute("SELECT generation FROM host_authority WHERE singleton = 1").fetchone
        )
        match row:
            case None | (None,) | (0,):
                pass
            case (int() as generation,):
                return None, f"host authority generation {generation} is not 0"
            case _:
                return None, "the host authority row is malformed"
    return head, None


def _has_host_node(conn: sqlite3.Connection) -> bool:
    row = object_of(
        conn.execute(
            "SELECT 1 FROM pragma_table_info(?) WHERE name = 'host_node'", (_TABLE,)
        ).fetchone
    )
    return row is not None


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        object_of(
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
            ).fetchone
        )
        is not None
    )
