"""Record agents' hosts in a test home's registry.

A host routes and writes an agent by `host_agent_registry.host_node`. A test that builds a node
without the registry import a real boot runs records the host of each agent here. The columns
are the registry's own, so a home whose `host.db` already holds the full registry accepts the
same rows.
"""

from __future__ import annotations

from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.db.sqlite.schema import ensure_database
from meiva_meta_harness.storage.schemas.host import HOST_DB


def _ensure(database: Path) -> None:
    ensure_database(database, HOST_DB, darwin=False, timeout_s=5.0)


def _record_host(conn: Connection, agent: UUID, host_node: str | None, *, local_node: str) -> None:
    local = host_node == local_node
    _ = conn.execute(
        "INSERT INTO host_agent_registry (agent_uuid, kind, status, display_to_user, "
        "entry_json, position, created_at, updated_at, host_node) "
        "VALUES (?, ?, ?, 1, '{}', "
        "(SELECT COALESCE(MAX(position), -1) + 1 FROM host_agent_registry), '', '', ?) "
        "ON CONFLICT (agent_uuid) DO UPDATE SET kind = excluded.kind, "
        "status = excluded.status, host_node = excluded.host_node",
        (
            str(agent),
            "configured" if local else "route",
            "active" if local else "remote",
            host_node,
        ),
    )


def record_host(database: Path, agent: UUID, host_node: str | None, *, local_node: str) -> None:
    """Record (or replace) one agent's host; a local agent is an active configured row."""
    _ensure(database)
    with HOST_DB.write(database, darwin=False, timeout_s=5.0) as conn:
        _record_host(conn, agent, host_node, local_node=local_node)


def record_hosts(database: Path, local_node: str, *routes: tuple[UUID, str]) -> None:
    """Record each configured Agent or route host."""
    _ensure(database)
    with HOST_DB.write(database, darwin=False, timeout_s=5.0) as conn:
        for agent, host_node in routes:
            _record_host(conn, agent, host_node, local_node=local_node)


def record_local(database: Path, local_node: str, *agents: UUID) -> None:
    """Record agents this node hosts."""
    for agent in agents:
        record_host(database, agent, local_node, local_node=local_node)
