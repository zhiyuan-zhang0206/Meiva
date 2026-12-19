from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from base.cluster.authority.peer_contract.authority import AuthorityState, AuthorityStatus
from base.cluster.authority.peer_contract.authority_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.db.sqlite.write import write_transaction


def _write(path: Path):
    return write_transaction(path, darwin=False, timeout_s=0)


def test_agent_authority_binds_one_database_to_cluster_and_agent(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    store = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    with _write(database) as conn:
        store.create_schema(conn)
        assert store.read(conn) == AuthorityState(AGENT, local_node="mini")
        with pytest.raises(PeerContractError, match="another scope"):
            _ = AgentAuthorityStore(CLUSTER, OTHER_AGENT, "mini").read(conn)
        with pytest.raises(PeerContractError, match="another scope"):
            _ = AgentAuthorityStore("other-cluster", AGENT, "mini").read(conn)
        store.create_schema(conn)


def test_agent_authority_requires_a_transaction_and_a_committed_scope(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    store = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    with _write(database) as conn:
        _ = conn.execute("CREATE TABLE placeholder (singleton INTEGER) STRICT")
    with (
        _write(database) as conn,
        pytest.raises(sqlite3.OperationalError, match="no such table: host_authority"),
    ):
        _ = store.read(conn)
    with _write(database) as conn:
        store.create_schema(conn)
    raw = sqlite3.connect(database)
    try:
        with pytest.raises(PeerContractError, match="open write transaction"):
            _ = store.read(raw)
    finally:
        raw.close()


def test_copied_agent_authority_is_bound_to_its_scope(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    store = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    with _write(source) as conn:
        store.create_schema(conn)
    _ = shutil.copyfile(source, target)
    with _write(target) as conn:
        other = AgentAuthorityStore(CLUSTER, AGENT, "air")
        assert other.read(conn) == AuthorityState(AGENT, local_node="air")
        with pytest.raises(PeerContractError, match="another scope"):
            _ = AgentAuthorityStore(CLUSTER, OTHER_AGENT, "air").read(conn)


def test_authority_status_names_only_active() -> None:
    assert list(AuthorityStatus) == [AuthorityStatus.ACTIVE]
