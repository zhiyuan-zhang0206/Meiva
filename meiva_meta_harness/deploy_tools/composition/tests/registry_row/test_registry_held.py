"""What the running Host holds of the Agent registry is what the database has."""

from __future__ import annotations

from collections.abc import Callable, MutableMapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from sqlite3 import OperationalError
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.clock.tests.fakes import system_clock
from base.db.sqlite.commit_signal import on_commit
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, Move
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    RegistryConflictError,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.moving.tests.move_hosts import two_hosts
from meiva_meta_harness.deploy_tools.composition.host_process import (
    bridge_model_persister,
)
from meiva_meta_harness.deploy_tools.composition.nesting import agent_nester
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT

_NEW = UUID("0190a000-0000-7000-8000-000000000777")


_WRITES: dict[str, Callable[[HostRegistry], object]] = {
    "register": lambda registry: registry.register(_entry(registry.home, _NEW, parent=AGENT)),
    "set_nested_under": lambda registry: registry.set_nested_under(AGENT, OTHER_AGENT),
    "update_model": lambda registry: registry.update_model(
        AGENT, model="new-model", reasoning_effort="high"
    ),
    "set_moving": lambda registry: registry.set_moving(
        AGENT,
        Move(transfer_id="0" * 32, target="beta", workspace=registry.home, message="more memory"),
    ),
    "remove": lambda registry: registry.remove(AGENT),
}


def _entry(home: Path, agent: UUID, **settings: object) -> AgentConfig:
    return AgentConfig.model_validate(
        {"agent": agent, "workspace": home / str(agent), "activate": True, **settings}
    )


def _registry(home: Path, changed: Callable[[], None] = lambda: None) -> HostRegistry:
    registry = HostRegistry(home, darwin=False, now=system_clock().now, changed=changed)
    registry.seed(source_sha256="fixture", agents=(_entry(home, AGENT), _entry(home, OTHER_AGENT)))
    registry.load()
    return registry


def _in_database(registry: HostRegistry) -> dict[UUID, AgentConfig]:
    return {entry.agent: entry for entry in registry.entries()}


async def test_a_new_nesting_is_held_at_once(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, _):
        agent_nester(alpha.registry, alpha.writes)(AGENT, OTHER_AGENT)

        assert alpha.workers.harness.store.entries[AGENT].nested_under == OTHER_AGENT


async def test_the_model_a_bridge_session_reports_is_held_at_once(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, _):
        harness = alpha.workers.harness

        assert bridge_model_persister(alpha.registry, harness.models)(AGENT, "new-model", None)

        assert harness.store.effective(AGENT, None).model == "new-model"


@pytest.mark.parametrize("write", _WRITES.values(), ids=_WRITES)
def test_each_write_is_held_and_told(
    tmp_path: Path, write: Callable[[HostRegistry], object]
) -> None:
    told: list[dict[UUID, AgentConfig]] = []
    registry = _registry(tmp_path, lambda: told.append(dict(registry.agents)))
    before = dict(registry.agents)

    _ = write(registry)

    assert dict(registry.agents) == _in_database(registry) != before
    # Whoever is told already reads the new state.
    assert told == [_in_database(registry)]


def test_a_birth_that_is_rolled_back_is_not_held(tmp_path: Path) -> None:
    told: list[None] = []
    registry = _registry(tmp_path, lambda: told.append(None))
    before = dict(registry.agents)

    with pytest.raises(RegistryConflictError, match="session"), registry.write() as conn:
        registry.register_in(conn, _entry(tmp_path, _NEW))
        # Not before the commit either.
        assert _NEW not in registry.agents
        raise RegistryConflictError("the session is bound already")

    assert dict(registry.agents) == before == _in_database(registry)
    assert told == []


def test_a_commit_that_raises_but_reached_the_database_is_held(tmp_path: Path) -> None:
    registry = _registry(tmp_path)

    def fail(_database: Path) -> None:
        raise OperationalError("disk I/O error")

    with on_commit(fail), pytest.raises(OperationalError):
        registry.set_nested_under(AGENT, OTHER_AGENT)

    assert registry.agents[AGENT].nested_under == OTHER_AGENT
    assert dict(registry.agents) == _in_database(registry)


def test_a_write_that_cannot_be_read_again_succeeds_and_is_held_later(tmp_path: Path) -> None:
    registry = _registry(tmp_path)

    with on_commit(lambda database: database.chmod(0)):
        registry.set_nested_under(AGENT, OTHER_AGENT)
    assert registry.agents[AGENT].nested_under is None

    registry.database.chmod(0o600)
    entry = registry.entry(AGENT)
    assert entry is not None and registry.agents[AGENT] == entry
    assert entry.nested_under == OTHER_AGENT


def test_what_is_handed_out_cannot_be_changed(tmp_path: Path) -> None:
    registry = _registry(tmp_path)

    with pytest.raises(ValidationError, match="frozen"):
        registry.agents[AGENT].label = "changed"
    assert not isinstance(registry.agents, MutableMapping)


@pytest.mark.parametrize("other", [AGENT, OTHER_AGENT], ids=["same agent", "another agent"])
def test_a_write_waits_until_the_one_before_it_is_held(tmp_path: Path, other: UUID) -> None:
    second: list[Future[object]] = []
    overtook: list[bool] = []

    def write(agent: UUID, model: str) -> object:
        return registry.update_model(agent, model=model, reasoning_effort=None)

    def start_second() -> None:
        if not second:
            second.append(threads.submit(write, other, "second"))
            # Were it not made to wait, it would be done long before.
            overtook.append(bool(wait(second, timeout=0.5).done))

    registry = _registry(tmp_path, start_second)
    with ThreadPoolExecutor(1) as threads:
        _ = write(AGENT, "first")
        _ = second[0].result(5)

    assert overtook == [False]
    assert registry.agents[other].model == "second"
    assert dict(registry.agents) == _in_database(registry)


def test_a_cloud_client_has_no_workspace(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.register(_entry(tmp_path, _NEW, runner=Runner.CLOUD))

    assert set(registry.agents) == {AGENT, OTHER_AGENT, _NEW}
    assert set(registry.workspaces) == {AGENT, OTHER_AGENT}
    assert len(registry.workspaces) == 2 and registry.workspaces.get(_NEW) is None
