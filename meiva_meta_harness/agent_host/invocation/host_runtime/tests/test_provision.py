"""Cold and repeated host provisioning: Meiva Harness custody, workspaces, idempotence."""

from __future__ import annotations

import stat
import threading
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.db.sqlite.schema import SchemaVersionError, SqliteSchema
from base.lm.harness.session.failure import HarnessStillRunningError
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    MeivaHarnessProfile,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import (
    ensure_bridge_workspace,
    ensure_existing_agent_dbs,
    provision,
    stop_old_harnesses,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB_VERSION

from .host_fixture import fixture_host


def test_second_provision_writes_nothing(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        agents=[],
        port=1,
    )
    first = provision(writes, config, home=home, user_home=home)
    database = writes.node.host_db

    def snapshot() -> tuple[int, int, int]:
        wal = database.with_name(database.name + "-wal")
        stat = database.stat()
        return stat.st_mtime_ns, stat.st_size, wal.stat().st_size if wal.exists() else 0

    before = snapshot()
    assert provision(writes, config, home=home, user_home=home) == first
    assert snapshot() == before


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

    with pytest.raises(SchemaVersionError, match=f"version 3, expected {AGENT_DB_VERSION}"):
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
    )
    with pytest.raises(SchemaVersionError, match=f"version 3, expected {AGENT_DB_VERSION}"):
        _ = provision(writes, config, home=home, user_home=home)
    assert database.read_bytes() == before


def test_an_agent_whose_database_was_never_finished_starts_with_a_new_one(tmp_path: Path) -> None:
    """The previous Host was killed between creating the file and committing its schema."""
    home = tmp_path.resolve()
    writes = fixture_host(home)
    unfinished = home / str(OTHER_AGENT) / "agent.db"
    unfinished.parent.mkdir()
    record_local(writes.node.host_db, writes.node.local_node, OTHER_AGENT)
    ensure_existing_agent_dbs(writes)
    assert not unfinished.exists()
    unfinished.touch(mode=0o600)
    finished = (home / str(AGENT) / "agent.db").read_bytes()

    ensure_existing_agent_dbs(writes)

    assert list(unfinished.parent.iterdir()) == []
    assert (home / str(AGENT) / "agent.db").read_bytes() == finished
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        antigravity=Path("/usr/bin/false"),
        agents=[
            AgentConfig(
                agent=OTHER_AGENT,
                host_node="mini",
                workspace=home / "workspaces" / str(OTHER_AGENT),
                activate=True,
                harness=Harness.ANTIGRAVITY,
            )
        ],
        port=1,
    )
    assert OTHER_AGENT in provision(writes, config, home=home, user_home=home).local_agents
    with writes.local_turn_transaction(OTHER_AGENT, write=False) as (_, authority):
        assert authority.writable


def test_bridge_home_provisions_private_workspace_and_record_free_stays_without(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    bridge_ws = home / "workspaces" / str(AGENT)
    record_free_ws = home / "workspaces" / str(OTHER_AGENT)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    (home / str(OTHER_AGENT)).mkdir()
    writes.activate(OTHER_AGENT)
    record_local(writes.node.host_db, writes.node.local_node, OTHER_AGENT)
    with writes.local_turn_transaction(OTHER_AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        antigravity=Path("/usr/bin/false"),
        agents=[
            AgentConfig(
                agent=AGENT,
                host_node="mini",
                workspace=bridge_ws,
                activate=True,
                harness=Harness.ANTIGRAVITY,
            ),
            AgentConfig(
                agent=OTHER_AGENT,
                host_node="mini",
                workspace=record_free_ws,
                activate=True,
                harness=Harness.ANTIGRAVITY,
                record_free=True,
            ),
        ],
        port=1,
    )
    first = provision(writes, config, home=home, user_home=home)
    assert first.local_agents == frozenset({AGENT, OTHER_AGENT})
    assert first.attached_agents == frozenset({AGENT})
    assert first.record_free_agents == frozenset({OTHER_AGENT})
    assert dict(first.workspaces) == {AGENT: bridge_ws.resolve()}
    assert bridge_ws.is_dir()
    assert stat.S_IMODE(bridge_ws.stat().st_mode) == 0o700
    assert not record_free_ws.exists()

    second = provision(writes, config, home=home, user_home=home)
    assert second.workspaces == first.workspaces


@pytest.mark.parametrize("kind", ("symlink", "protected", "overlap"))
def test_bridge_home_rejects_unsafe_workspace_and_stays_inactive(tmp_path: Path, kind: str) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    target = home / "real-target"
    other_ws = home / "workspaces" / str(OTHER_AGENT)
    if kind == "symlink":
        target.mkdir(mode=0o700)
        ws = home / "workspaces" / str(AGENT)
        ws.parent.mkdir(mode=0o700)
        ws.symlink_to(target)
    elif kind == "protected":
        ws = home / "state" / "bridge-ws"
    else:
        other_ws.mkdir(parents=True, mode=0o700)
        ws = other_ws / "nested"
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        antigravity=Path("/usr/bin/false"),
        agents=[
            AgentConfig(
                agent=AGENT,
                host_node="mini",
                workspace=ws,
                activate=True,
                harness=Harness.ANTIGRAVITY,
            ),
            AgentConfig(
                agent=OTHER_AGENT,
                host_node="mini",
                workspace=other_ws,
                activate=False,
                harness=Harness.ANTIGRAVITY,
            ),
        ],
        port=1,
    )
    result = provision(writes, config, home=home, user_home=home)
    assert AGENT not in result.local_agents
    assert AGENT not in result.attached_agents
    assert AGENT not in result.workspaces
    if kind in ("protected", "overlap"):
        assert not ws.exists()
    with pytest.raises(ValueError):
        _ = ensure_bridge_workspace(ws, home=home, other_workspaces=(other_ws,))


def test_old_harnesses_are_stopped_at_the_same_time() -> None:
    both_stopping = threading.Barrier(2, timeout=10)

    def stop(_agent: UUID) -> None:
        _ = both_stopping.wait()

    assert stop_old_harnesses([AGENT, OTHER_AGENT], stop) == frozenset()


def test_only_an_agent_whose_harness_record_is_unusable_stays_inactive() -> None:
    def stop(agent: UUID) -> None:
        if agent == AGENT:
            raise ValueError("Invalid process identity")
        raise HarnessStillRunningError((7,))

    assert stop_old_harnesses([AGENT, OTHER_AGENT], stop) == {AGENT}
