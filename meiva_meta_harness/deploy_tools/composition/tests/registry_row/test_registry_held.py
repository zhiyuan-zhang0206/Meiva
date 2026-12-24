"""What the running Host holds of the Agent registry is what the database has."""

from __future__ import annotations

import sys
from collections.abc import Callable, Generator, MutableMapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path
from sqlite3 import OperationalError
from threading import Event, current_thread, get_ident
from threading import enumerate as all_threads
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveHostModel
from base.clock.tests.fakes import system_clock
from base.db.sqlite.commit_signal import on_commit
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, Move
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    RegistryConflictError,
    RegistryUnsettledError,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import user_worker_identities
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.moving.tests.move_hosts import two_hosts
from meiva_meta_harness.deploy_tools.composition.nesting import agent_nester
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT

_NEW = UUID("0190a000-0000-7000-8000-000000000777")


_WRITES: dict[str, Callable[[HostRegistry], object]] = {
    "register": lambda registry: registry.register(_entry(registry.home, _NEW, parent=AGENT)),
    "set_nested_under": lambda registry: registry.set_nested_under(AGENT, OTHER_AGENT),
    "update_model": lambda registry: registry.update_model(AGENT, "new-model", "high"),
    "set_workspace": lambda registry: registry.set_workspace(AGENT, registry.home),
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


@contextmanager
def _database_opens(opened: Callable[[str], None]) -> Generator[None]:
    """Calls `opened` just before this thread opens a database."""
    thread, watching = get_ident(), True

    def hook(event: str, args: tuple[object, ...]) -> None:
        if watching and event == "sqlite3.connect" and get_ident() == thread:
            opened(str(args[0]))

    # A hook cannot be taken out again.
    sys.addaudithook(hook)
    try:
        yield
    finally:
        watching = False


def _in_database(registry: HostRegistry) -> dict[UUID, AgentConfig]:
    return {entry.agent: entry for entry in registry.entries()}


async def test_a_new_nesting_is_held_at_once(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, _):
        agent_nester(alpha.registry, alpha.writes)(AGENT, OTHER_AGENT)

        assert alpha.workers.harness.store.entries[AGENT].nested_under == OTHER_AGENT


async def test_a_bridge_agent_runs_on_the_model_its_row_has(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, _):
        harness, registry = alpha.workers.harness, alpha.registry
        registry.register(_entry(tmp_path, _NEW, parent=AGENT, runner=Runner.BRIDGE))
        running = registry.view(harness.live_model)
        workers = user_worker_identities(
            registry, {_NEW: Harness.CLAUDE_CODE}, harness.running_model
        )
        # What was once put beside the registry has no say.
        harness.models[_NEW] = LiveHostModel(model="an-older-report", reasoning_effort=None)

        for model, effort in (("first", "high"), ("second", None)):
            assert registry.update_model(_NEW, model, effort)

            assert running[_NEW] == LiveHostModel(model=model, reasoning_effort=effort)
            assert workers[_NEW].model == _in_database(registry)[_NEW].model == model
            assert not registry.update_model(_NEW, model, effort)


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


def test_a_committed_write_is_held_though_the_database_cannot_be_read(tmp_path: Path) -> None:
    told: list[None] = []
    registry = _registry(tmp_path, lambda: told.append(None))

    with on_commit(lambda database: database.chmod(0)):
        registry.set_nested_under(AGENT, OTHER_AGENT)

    assert registry.agents[AGENT].nested_under == OTHER_AGENT
    assert told == [None]
    registry.database.chmod(0o600)
    assert dict(registry.agents) == _in_database(registry)


def test_a_write_that_leaves_an_unreadable_row_is_not_committed(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    before = dict(registry.agents)

    with pytest.raises(ValidationError), registry.write() as conn:
        _ = conn.execute("UPDATE host_agent_registry SET entry_json = '{}'")

    assert dict(registry.agents) == before == _in_database(registry)


def test_while_the_outcome_of_a_write_is_unknown_nothing_is_given_out(tmp_path: Path) -> None:
    told = Event()
    registry = _registry(tmp_path, told.set)

    def fail(database: Path) -> None:
        database.chmod(0)
        raise OperationalError("disk I/O error")

    with on_commit(fail), pytest.raises(OperationalError, match="disk I/O error"):
        registry.set_nested_under(AGENT, OTHER_AGENT)

    opened: list[str] = []
    with _database_opens(opened.append):
        for read in (
            lambda: registry.agents[AGENT],
            lambda: dict(registry.agents),
            lambda: registry.workspaces.get(AGENT),
        ):
            with pytest.raises(RegistryUnsettledError):
                _ = read()
    # A reader may be on the event loop.
    assert opened == []
    with pytest.raises(OperationalError):
        registry.remove(OTHER_AGENT)
    assert not told.is_set()

    # Nobody writes or asks again, and it settles all the same.
    registry.database.chmod(0o600)
    assert told.wait(10)
    assert registry.agents[AGENT].nested_under == OTHER_AGENT
    assert dict(registry.agents) == _in_database(registry)


def test_nothing_is_given_out_while_the_rows_are_read_after_a_failed_commit(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path)
    committed = False
    refused: list[bool] = []

    def fail(_database: Path) -> None:
        nonlocal committed
        committed = True
        raise OperationalError("disk I/O error")

    def opened(_database: str) -> None:
        if committed:
            try:
                _ = registry.agents[AGENT]
            except RegistryUnsettledError:
                refused.append(True)
            else:
                refused.append(False)

    with _database_opens(opened), on_commit(fail), pytest.raises(OperationalError):
        registry.set_nested_under(AGENT, OTHER_AGENT)

    assert refused and all(refused)
    assert registry.agents[AGENT].nested_under == OTHER_AGENT


def test_one_thread_at_a_time_settles_a_registry(tmp_path: Path) -> None:
    told = Event()
    registry = _registry(tmp_path, told.set)
    others = set(all_threads())

    def fail(database: Path) -> None:
        database.chmod(0)
        raise OperationalError("disk I/O error")

    def fail_to_write(model: str) -> None:
        with on_commit(fail), pytest.raises(OperationalError):
            _ = registry.update_model(AGENT, model, None)
        registry.database.chmod(0o600)

    for turn in range(3):
        fail_to_write(f"unknown-{turn}")
        assert registry.update_model(AGENT, f"known-{turn}", None)
    retrying = [thread for thread in all_threads() if thread not in others]
    assert len(retrying) == 1

    # Once that one has left, the next unknown outcome gets its own.
    retrying[0].join(10)
    assert not retrying[0].is_alive()
    told.clear()
    fail_to_write("unknown-again")
    assert told.wait(10)
    assert registry.agents[AGENT].model == "unknown-again"


# Only the exception this test raises in that thread.
@pytest.mark.filterwarnings(
    "ignore:Exception in thread agent-registry:pytest.PytestUnhandledThreadExceptionWarning"
)
def test_a_retry_that_ends_abnormally_leaves_room_for_the_next(tmp_path: Path) -> None:
    writer, ended, told = get_ident(), Event(), Event()
    raised_in: list[str] = []

    def changed() -> None:
        if get_ident() != writer and not raised_in:
            raised_in.append(current_thread().name)
            ended.set()
            raise SystemExit
        told.set()

    registry = _registry(tmp_path, changed)

    def fail(database: Path) -> None:
        database.chmod(0)
        raise OperationalError("disk I/O error")

    for model, settled in (("first", ended), ("second", told)):
        with on_commit(fail), pytest.raises(OperationalError):
            _ = registry.update_model(AGENT, model, None)
        registry.database.chmod(0o600)
        assert settled.wait(10)
        assert registry.agents[AGENT].model == model
    assert raised_in == ["agent-registry"]


def test_the_next_write_settles_what_the_last_one_left_open(tmp_path: Path) -> None:
    registry = _registry(tmp_path)

    def fail(database: Path) -> None:
        database.chmod(0)
        raise OperationalError("disk I/O error")

    with on_commit(fail), pytest.raises(OperationalError):
        registry.set_nested_under(AGENT, OTHER_AGENT)
    registry.database.chmod(0o600)
    registry.register(_entry(tmp_path, _NEW))

    assert _NEW in registry.agents and registry.agents[AGENT].nested_under == OTHER_AGENT
    assert dict(registry.agents) == _in_database(registry)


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
        return registry.update_model(agent, model, None)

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
