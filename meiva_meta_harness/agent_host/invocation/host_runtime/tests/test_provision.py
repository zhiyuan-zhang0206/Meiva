"""Cold and repeated host provisioning: legacy alias edits, Meiva Harness custody, idempotence."""

from __future__ import annotations

from pathlib import Path

import pytest

from base.api_contracts.agent_contract import Harness
from base.db.sqlite.schema import SchemaVersionError, SqliteSchema
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    MeivaHarnessProfile,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import (
    ensure_existing_agent_dbs,
    provision,
)
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAliasEntry
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB

from .host_fixture import fixture_host


def test_cold_provision_applies_legacy_alias_table_edits(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        agents=[],
        port=1,
    )
    with HOST_DB.write(writes.node.host_db, darwin=False, timeout_s=0) as conn:
        _ = conn.execute(
            "CREATE TABLE legacy_agent_alias_head ("
            "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), digest TEXT NOT NULL) STRICT"
        )
        _ = conn.execute(
            "INSERT INTO legacy_agent_alias_head (singleton, digest) VALUES (1, ?)", ("b" * 64,)
        )
    config.legacy_aliases = [LegacyAliasEntry(alias=42, agent=AGENT)]
    for _ in range(2):
        index = provision(writes, config, home=home, user_home=home).aliases
        assert index is not None and index.by_alias == {42: AGENT}
    config.legacy_aliases = [
        LegacyAliasEntry(alias=42, agent=AGENT),
        LegacyAliasEntry(alias=43, agent=OTHER_AGENT),
    ]
    edited = provision(writes, config, home=home, user_home=home).aliases
    assert edited is not None and edited.by_alias == {42: AGENT, 43: OTHER_AGENT}
    config.legacy_aliases = None
    assert provision(writes, config, home=home, user_home=home).aliases is None


@pytest.mark.parametrize("state", ["local", "cold", "wrong_alias"])
def test_meiva_harness_original_identity_requires_its_alias(tmp_path: Path, state: str) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    agent = OTHER_AGENT if state == "cold" else AGENT
    alias = 43 if state == "wrong_alias" else 42
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        meiva_harness_executable=home / "bin" / "meiva-agent-runtime",
        agents=[
            AgentConfig(
                agent=agent,
                host_node="mini",
                workspace=home,
                activate=True,
                harness=Harness.MEIVA,
                model="claude-haiku-4-5-20251001",
                meiva_harness=MeivaHarnessProfile(thread_id=42, delivery="prefix"),
            )
        ],
        port=1,
        legacy_aliases=[LegacyAliasEntry(alias=alias, agent=agent)],
    )
    result = provision(writes, config, home=home, user_home=home)
    assert result.local_agents == ({agent} if state != "wrong_alias" else set())
    if state == "cold":
        with AGENT_DB.read(home / str(agent) / "agent.db", timeout_s=0) as conn:
            assert conn.execute("PRAGMA user_version").fetchone() == (AGENT_DB.version,)


def test_second_provision_writes_nothing(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        agents=[],
        port=1,
        legacy_aliases=[LegacyAliasEntry(alias=42, agent=AGENT)],
    )
    first = provision(writes, config, home=home, user_home=home)
    database = writes.node.host_db

    def snapshot() -> tuple[int, int, int]:
        wal = database.with_name(database.name + "-wal")
        stat = database.stat()
        return stat.st_mtime_ns, stat.st_size, wal.stat().st_size if wal.exists() else 0

    before = snapshot()
    second = provision(writes, config, home=home, user_home=home)
    assert snapshot() == before
    assert second.aliases is not None and first.aliases is not None
    assert second.aliases == first.aliases


def test_ensure_existing_agent_dbs_and_provision_fail_closed_on_undeclared_v3(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    database = home / str(AGENT) / "agent.db"
    database.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{database}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    v3_schema = SqliteSchema(version=3, ddl="CREATE TABLE legacy (id INTEGER PRIMARY KEY);")
    v3_schema.ensure(database, darwin=False, timeout_s=0)
    before = database.read_bytes()

    with pytest.raises(SchemaVersionError, match="version 3, expected 5"):
        ensure_existing_agent_dbs(writes)
    assert database.read_bytes() == before

    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        meiva_harness_executable=home / "bin" / "meiva-agent-runtime",
        agents=[
            AgentConfig(
                agent=AGENT,
                host_node="mini",
                workspace=home,
                activate=True,
                harness=Harness.MEIVA,
                model="claude-haiku-4-5-20251001",
                meiva_harness=MeivaHarnessProfile(thread_id=42, delivery="prefix"),
            )
        ],
        port=1,
        legacy_aliases=[LegacyAliasEntry(alias=42, agent=AGENT)],
    )
    with pytest.raises(SchemaVersionError, match="version 3, expected 5"):
        _ = provision(writes, config, home=home, user_home=home)
    assert database.read_bytes() == before


def test_ensure_existing_agent_dbs_skips_missing_and_rejects_empty_v0(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    missing_dir = home / str(OTHER_AGENT)
    missing_dir.mkdir()
    ensure_existing_agent_dbs(writes)
    assert not (missing_dir / "agent.db").exists()

    empty_db = missing_dir / "agent.db"
    empty_db.touch()
    with pytest.raises(SchemaVersionError, match="version 0, expected 5"):
        ensure_existing_agent_dbs(writes)
    assert empty_db.stat().st_size == 0
