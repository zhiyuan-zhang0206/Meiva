"""The registry's `host_node`: the column migration, the boot backfill and the boot preflight."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from uuid import UUID

import pytest

from base.cluster.authority.hosting import (
    HostNodePreflightError,
    backfill_host_nodes,
    ensure_host_node_column,
    preflight_host,
    read_hosting,
)

_LOCAL = UUID("0190a000-0000-7000-8000-0000000000a1")
_ROUTE = UUID("0190a000-0000-7000-8000-0000000000b2")
_REGISTRY_WITHOUT_HOST = """
    CREATE TABLE host_agent_registry (
        agent_uuid TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        position INTEGER NOT NULL UNIQUE,
        updated_at TEXT NOT NULL
    ) STRICT
"""


def _old_host_db(home: Path) -> Path:
    """A host.db as the previous release wrote it: no `host_node` column."""
    database = home / "host.db"
    with sqlite3.connect(database) as conn:
        _ = conn.execute(_REGISTRY_WITHOUT_HOST)
        _ = conn.execute(
            "INSERT INTO host_agent_registry VALUES (?, 'configured', 'active', 0, 'then')",
            (str(_LOCAL),),
        )
        _ = conn.execute(
            "INSERT INTO host_agent_registry VALUES (?, 'route', 'remote', 1, 'then')",
            (str(_ROUTE),),
        )
    return database


def _agent_db(
    agents: Path,
    agent: UUID,
    links: tuple[tuple[int, str], ...],
    *,
    authority: int | None = None,
    chain: bool = True,
) -> Path:
    directory = agents / str(agent)
    directory.mkdir(parents=True)
    database = directory / "agent.db"
    with sqlite3.connect(database) as conn:
        if chain:
            _ = conn.execute("CREATE TABLE placement_link (generation INTEGER, host_node TEXT)")
            _ = conn.executemany("INSERT INTO placement_link VALUES (?, ?)", links)
            _ = conn.execute(
                "CREATE TABLE host_authority (singleton INTEGER PRIMARY KEY, generation INTEGER)"
            )
            _ = conn.execute("INSERT INTO host_authority VALUES (1, ?)", (authority,))
        else:
            _ = conn.execute("CREATE TABLE timeline (id INTEGER)")
    return database


def _hosts(host_db: Path) -> dict[str, tuple[str | None, str]]:
    with sqlite3.connect(host_db) as conn:
        rows = conn.execute(
            "SELECT agent_uuid, host_node, updated_at FROM host_agent_registry"
        ).fetchall()
    return {agent: (host, updated) for agent, host, updated in rows}


def test_column_is_added_nullable_to_an_old_registry(tmp_path: Path) -> None:
    host_db = _old_host_db(tmp_path)
    with sqlite3.connect(host_db) as conn:
        assert read_hosting(conn, (_LOCAL,))[_LOCAL].host_node is None
        ensure_host_node_column(conn)
        ensure_host_node_column(conn)
        _ = conn.execute(
            "INSERT INTO host_agent_registry (agent_uuid, kind, status, position, updated_at) "
            "VALUES ('older-release', 'configured', 'active', 2, 'now')"
        )
        assert read_hosting(conn, (_LOCAL,))[_LOCAL].active


def test_backfill_names_local_and_route_hosts_once(tmp_path: Path) -> None:
    host_db = _old_host_db(tmp_path)
    agents = tmp_path / "agents"
    _ = _agent_db(agents, _LOCAL, (), chain=False)
    _ = _agent_db(agents, _ROUTE, ((0, "mini"),), authority=None)

    written = backfill_host_nodes(host_db, agents, "air", darwin=False, timeout_s=5.0)

    assert written == 2
    assert _hosts(host_db) == {str(_LOCAL): ("air", "then"), str(_ROUTE): ("mini", "then")}
    assert backfill_host_nodes(host_db, agents, "other", darwin=False, timeout_s=5.0) == 0
    assert _hosts(host_db)[str(_LOCAL)] == ("air", "then")


def test_backfill_refuses_a_route_without_a_link(tmp_path: Path) -> None:
    host_db = _old_host_db(tmp_path)
    agents = tmp_path / "agents"
    database = _agent_db(agents, _ROUTE, ())

    with pytest.raises(HostNodePreflightError) as raised:
        _ = backfill_host_nodes(host_db, agents, "air", darwin=False, timeout_s=5.0)

    assert raised.value.agent == str(_ROUTE)
    assert raised.value.database == database
    with sqlite3.connect(host_db) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(host_agent_registry)")}
    assert "host_node" not in columns, "a refused backfill writes nothing"


@pytest.mark.parametrize(
    ("links", "authority", "problem"),
    [
        (((0, "air"), (1, "mini")), 1, "placement generation 1 is not 0"),
        (((0, "air"),), 1, "host authority generation 1 is not 0"),
    ],
)
def test_preflight_names_the_agent_and_file_of_a_later_generation(
    tmp_path: Path, links: tuple[tuple[int, str], ...], authority: int, problem: str
) -> None:
    host_db = _old_host_db(tmp_path)
    agents = tmp_path / "agents"
    database = _agent_db(agents, _LOCAL, links, authority=authority)

    with pytest.raises(HostNodePreflightError, match=problem) as raised:
        preflight_host(host_db, agents, timeout_s=5.0)

    assert str(_LOCAL) in str(raised.value)
    assert str(database) in str(raised.value)


def test_preflight_refuses_a_route_database_without_a_link(tmp_path: Path) -> None:
    host_db = _old_host_db(tmp_path)
    agents = tmp_path / "agents"
    database = _agent_db(agents, _ROUTE, ())

    with pytest.raises(HostNodePreflightError, match="no placement link") as raised:
        preflight_host(host_db, agents, timeout_s=5.0)

    assert raised.value.database == database


def test_preflight_accepts_generation_zero_and_agents_without_a_chain(tmp_path: Path) -> None:
    host_db = _old_host_db(tmp_path)
    agents = tmp_path / "agents"
    _ = _agent_db(agents, _LOCAL, (), chain=False)
    _ = _agent_db(agents, _ROUTE, ((0, "mini"),), authority=0)

    preflight_host(host_db, agents, timeout_s=5.0)
