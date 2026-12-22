"""Put Agents on a test home's host.

A host has an Agent when its registry has a row for it. A test that builds a host without the
birth a real one runs records its Agents here; a home whose `host.db` already holds the full
registry keeps the rows it has.
"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from base.db.sqlite.schema import ensure_database
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.storage.schemas.host import HOST_DB


def record_hosted(database: Path, *agents: UUID, runner: Runner = Runner.HOST) -> None:
    """Record active Agents on this host."""
    ensure_database(database, HOST_DB, darwin=False, timeout_s=5.0)
    with HOST_DB.write(database, darwin=False, timeout_s=5.0) as conn:
        for agent in agents:
            _ = conn.execute(
                "INSERT INTO host_agent_registry (agent_uuid, runner, entry_json, position) "
                "VALUES (?, ?, ?, (SELECT COALESCE(MAX(position), -1) + 1 "
                "FROM host_agent_registry)) ON CONFLICT (agent_uuid) DO NOTHING",
                (str(agent), runner, '{"activate":true}'),
            )


def set_runner(database: Path, agent: UUID, runner: Runner) -> None:
    """Record an Agent on this host and say who runs it."""
    record_hosted(database, agent)
    with HOST_DB.write(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE host_agent_registry SET runner = ? WHERE agent_uuid = ?", (runner, str(agent))
        )


def drop_hosted(database: Path, agent: UUID) -> None:
    """Take an Agent off this host."""
    ensure_database(database, HOST_DB, darwin=False, timeout_s=5.0)
    with HOST_DB.write(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute("DELETE FROM host_agent_registry WHERE agent_uuid = ?", (str(agent),))
