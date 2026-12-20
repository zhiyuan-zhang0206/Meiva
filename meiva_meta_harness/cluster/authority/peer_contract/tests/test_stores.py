from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from meiva_meta_harness.cluster.authority.peer_contract.authority import (
    AuthorityState,
    AuthorityStatus,
)
from meiva_meta_harness.cluster.authority.peer_contract.authority_store import AgentAuthorityStore
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.cluster.authority.peer_contract.trust import PeerContractError
from meiva_meta_harness.storage.schemas.agent import AGENT_DB


def _write(path: Path):
    return AGENT_DB.write(path, darwin=False, timeout_s=0)


def test_agent_authority_binds_one_database_to_cluster_and_agent(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    store = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    AGENT_DB.ensure(database, darwin=False, timeout_s=2)
    with _write(database) as conn:
        store.initialize(conn)
        assert store.read(conn) == AuthorityState(AGENT, local_node="mini")
        with pytest.raises(PeerContractError, match="another scope"):
            _ = AgentAuthorityStore(CLUSTER, OTHER_AGENT, "mini").read(conn)
        with pytest.raises(PeerContractError, match="another scope"):
            _ = AgentAuthorityStore("other-cluster", AGENT, "mini").read(conn)
        store.initialize(conn)


def test_agent_authority_requires_a_transaction_and_a_committed_scope(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    store = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    AGENT_DB.ensure(database, darwin=False, timeout_s=2)
    with _write(database) as conn:
        with pytest.raises(PeerContractError, match="scope is missing"):
            _ = store.read(conn)
        store.initialize(conn)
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
    AGENT_DB.ensure(source, darwin=False, timeout_s=2)
    with _write(source) as conn:
        store.initialize(conn)
    _ = shutil.copyfile(source, target)
    with _write(target) as conn:
        other = AgentAuthorityStore(CLUSTER, AGENT, "air")
        assert other.read(conn) == AuthorityState(AGENT, local_node="air")
        with pytest.raises(PeerContractError, match="another scope"):
            _ = AgentAuthorityStore(CLUSTER, OTHER_AGENT, "air").read(conn)


def test_authority_status_names_only_active() -> None:
    assert list(AuthorityStatus) == [AuthorityStatus.ACTIVE]
