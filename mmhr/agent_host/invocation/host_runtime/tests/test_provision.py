"""Cold and repeated host provisioning: Meiva Harness custody, workspaces, idempotence."""

from __future__ import annotations

import stat
import threading
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.runtime.agent.agent_contract import Harness
from base.db.sqlite.schema import SqliteSchema
from base.lm.harness.session.failure import HarnessStillRunningError
from mmhr.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    MeivaHarnessProfile,
)
from mmhr.agent_host.invocation.host_runtime.provision import (
    ensure_existing_agent_dbs,
    provision,
    stop_old_harnesses,
)
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import (
    record_hosted,
    set_runner,
)
from mmhr.domain.inbox.host_write import NotCurrentHostError
from mmhr.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from mmhr.storage.schemas.agent import AGENT_DB_VERSION

from .host_fixture import fixture_host, seeded_registry


def test_second_provision_writes_nothing(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        agents=[],
        port=1,
    )
    registry = seeded_registry(home, *config.agents)
    first = provision(writes, config, registry, home=home, user_home=home)
    database = writes.node.host_db

    def snapshot() -> tuple[int, int, int]:
        wal = database.with_name(database.name + "-wal")
        stat = database.stat()
        return stat.st_mtime_ns, stat.st_size, wal.stat().st_size if wal.exists() else 0

    before = snapshot()
    assert provision(writes, config, registry, home=home, user_home=home) == first
    assert snapshot() == before


def test_an_agent_whose_database_has_no_step_to_this_release_is_left_out_alone(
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

    record_hosted(writes.node.host_db, OTHER_AGENT)
    # An Agent without a database says nothing about the release.
    assert ensure_existing_agent_dbs(writes, (AGENT, OTHER_AGENT))
    assert database.read_bytes() == before
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        meiva_harness_executable=home / "bin" / "meiva-agent-runtime",
        antigravity=Path("/usr/bin/false"),
        agents=[
            AgentConfig(
                agent=AGENT,
                activate=True,
                harness=Harness.MEIVA,
                model="claude-haiku-4-5-20251001",
                meiva_harness=MeivaHarnessProfile(thread_id=42, delivery="prefix"),
            ),
            AgentConfig(
                agent=OTHER_AGENT,
                activate=True,
                harness=Harness.ANTIGRAVITY,
            ),
        ],
        port=1,
    )
    registry = seeded_registry(home, *config.agents)
    assert provision(writes, config, registry, home=home, user_home=home).local_agents == {
        OTHER_AGENT
    }
    refusal = f"its database did not open: .*version 3, expected {AGENT_DB_VERSION}"
    with pytest.raises(NotCurrentHostError, match=refusal):
        writes.activate(AGENT)
    with (
        pytest.raises(NotCurrentHostError, match=refusal),
        writes.local_turn_transaction(AGENT, write=False),
    ):
        pytest.fail("the database was opened")
    assert database.read_bytes() == before


def test_an_agent_whose_database_was_never_finished_starts_with_a_new_one(tmp_path: Path) -> None:
    """The previous Host was killed between creating the file and committing its schema."""
    home = tmp_path.resolve()
    writes = fixture_host(home)
    unfinished = home / str(OTHER_AGENT) / "agent.db"
    unfinished.parent.mkdir()
    record_hosted(writes.node.host_db, OTHER_AGENT)
    assert not ensure_existing_agent_dbs(writes, (OTHER_AGENT,))
    assert not unfinished.exists()
    unfinished.touch(mode=0o600)
    finished = (home / str(AGENT) / "agent.db").read_bytes()

    assert not ensure_existing_agent_dbs(writes, (AGENT, OTHER_AGENT))

    assert list(unfinished.parent.iterdir()) == []
    assert (home / str(AGENT) / "agent.db").read_bytes() == finished
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        antigravity=Path("/usr/bin/false"),
        agents=[
            AgentConfig(
                agent=OTHER_AGENT,
                activate=True,
                harness=Harness.ANTIGRAVITY,
            )
        ],
        port=1,
    )
    registry = seeded_registry(home, *config.agents)
    assert (
        OTHER_AGENT in provision(writes, config, registry, home=home, user_home=home).local_agents
    )
    with writes.local_turn_transaction(OTHER_AGENT, write=False) as (_, hosted):
        assert hosted.active


def test_a_bridge_agent_gets_a_private_workspace_and_a_cloud_agent_none(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    bridge_ws = home / "workspaces" / str(AGENT)
    cloud_ws = home / "workspaces" / str(OTHER_AGENT)
    set_runner(writes.node.host_db, AGENT, Runner.BRIDGE)
    (home / str(OTHER_AGENT)).mkdir()
    writes.activate(OTHER_AGENT)
    record_hosted(writes.node.host_db, OTHER_AGENT)
    set_runner(writes.node.host_db, OTHER_AGENT, Runner.CLOUD)
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        antigravity=Path("/usr/bin/false"),
        agents=[
            AgentConfig(
                agent=AGENT,
                activate=True,
                runner=Runner.BRIDGE,
                harness=Harness.ANTIGRAVITY,
            ),
            AgentConfig(
                agent=OTHER_AGENT,
                activate=True,
                harness=Harness.ANTIGRAVITY,
                runner=Runner.CLOUD,
            ),
        ],
        port=1,
    )
    registry = seeded_registry(home, *config.agents)
    bridge_ws.mkdir(parents=True, mode=0o700)
    first = provision(writes, config, registry, home=home, user_home=home)
    assert first.local_agents == frozenset({AGENT, OTHER_AGENT})
    assert first.bridge_agents == frozenset({AGENT})
    assert first.cloud_agents == frozenset({OTHER_AGENT})
    assert bridge_ws.is_dir()
    assert stat.S_IMODE(bridge_ws.stat().st_mode) == 0o700
    assert not cloud_ws.exists()

    assert provision(writes, config, registry, home=home, user_home=home) == first


@pytest.mark.parametrize("kind", ("symlink", "missing", "file"))
def test_a_bridge_agent_rejects_an_unsafe_workspace_and_stays_inactive(
    tmp_path: Path, kind: str
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    set_runner(writes.node.host_db, AGENT, Runner.BRIDGE)
    workspace = home / "workspaces" / str(AGENT)
    workspace.parent.mkdir()
    if kind == "symlink":
        target = home / "real-target"
        target.mkdir()
        workspace.symlink_to(target)
    elif kind == "file":
        workspace.touch()
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        antigravity=Path("/usr/bin/false"),
        agents=[
            AgentConfig(
                agent=AGENT, activate=True, runner=Runner.BRIDGE, harness=Harness.ANTIGRAVITY
            )
        ],
        port=1,
    )
    registry = seeded_registry(home, *config.agents)
    result = provision(writes, config, registry, home=home, user_home=home)
    assert AGENT not in result.local_agents
    assert AGENT not in result.bridge_agents
    assert registry.workspaces[AGENT] == workspace


def test_old_harnesses_are_stopped_at_the_same_time() -> None:
    both_stopping = threading.Barrier(2, timeout=10)

    def stop(_agent: UUID) -> None:
        _ = both_stopping.wait()

    assert stop_old_harnesses([AGENT, OTHER_AGENT], stop) == {}


def test_only_an_agent_whose_harness_record_is_unusable_stays_inactive() -> None:
    def stop(agent: UUID) -> None:
        if agent == AGENT:
            raise ValueError("Invalid process identity")
        raise HarnessStillRunningError((7,))

    assert stop_old_harnesses([AGENT, OTHER_AGENT], stop) == {
        AGENT: "its harness process could not be reaped: Invalid process identity"
    }
