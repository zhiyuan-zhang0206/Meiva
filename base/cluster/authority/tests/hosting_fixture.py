"""Record agents' hosts in a test home's registry, as a host's boot backfill does.

A host routes and writes an agent by `host_agent_registry.host_node`. A test that builds a node
by activating or observing signed placements, without the registry import a real boot runs,
records the host of each placement here. The columns are the registry's own, so a home whose
`host.db` already holds the full registry accepts the same rows.
"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from base.cluster.authority.peer_contract.placement import PlacementLink
from base.db.sqlite.write import write_transaction

_REGISTRY = """
    CREATE TABLE IF NOT EXISTS host_agent_registry (
        agent_uuid TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('configured', 'managed', 'route')),
        status TEXT NOT NULL CHECK (status IN ('active', 'inactive', 'directory', 'remote')),
        parent_uuid TEXT,
        harness TEXT,
        model TEXT,
        reasoning_effort TEXT,
        workspace_path TEXT,
        display_to_user INTEGER NOT NULL CHECK (display_to_user IN (0, 1)),
        entry_json TEXT NOT NULL,
        position INTEGER NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        host_node TEXT
    ) STRICT
"""


def record_host(database: Path, agent: UUID, host_node: str | None, *, local_node: str) -> None:
    """Record (or replace) one agent's host; a local agent is an active configured row."""
    local = host_node == local_node
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(_REGISTRY)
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


def record_hosts(database: Path, local_node: str, *placements: PlacementLink) -> None:
    """Record the host each signed placement names."""
    for link in placements:
        record_host(database, link.agent, link.host_node, local_node=local_node)


def record_local(database: Path, local_node: str, *agents: UUID) -> None:
    """Record agents this node hosts."""
    for agent in agents:
        record_host(database, agent, local_node, local_node=local_node)
