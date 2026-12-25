"""A claimed native session is one Agent that every later boot opens as attached."""

import asyncio
import json
import sys
from contextlib import nullcontext
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from sqlite3 import Connection, OperationalError
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.db.sqlite.commit_signal import on_commit
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    ManagedBirthState,
    prepare_managed_birth,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_contracts import (
    BridgeClaim,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_identity import (
    BridgeIdentityStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.bridge_routes import (
    session_claims,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import provision
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    alone_alias_at_birth,
    birth_fixture,
    birth_writer,
    commit_that_raises,
    fixture_fleet,
    fixture_registry,
)

_DISCARDED = UUID("0190a000-0000-7000-8000-000000000004")
_CLAIMED = UUID("0190a000-0000-7000-8000-000000000003")
_SESSION = BridgeClaim(
    provider="codex",
    native_session_id="00000000-0000-4000-a000-00000000f027",
    label="Reviewer",
)


def _boot(request: BirthRequest, workspaces: Path) -> ManagedBirthState:
    # A restart reads the claimed Agent with the config, so its executable is in host.json.
    node = object_of(json.loads, request.config.read_text())
    assert is_object_dict(node)
    node["codex"] = str(Path("/usr/bin/false").resolve())
    _ = request.config.write_text(json.dumps(node))
    config = read_config(request.config, home=request.home).model_copy(
        update={
            "workspace_root": workspaces,
            "enable_sdk": True,
        }
    )
    state = prepare_managed_birth(
        config, registry=fixture_registry(request.home), meiva_home=request.home
    )
    assert state is not None
    return state


async def _ignore(_entry: AgentConfig) -> None:
    pass


def _births(request: BirthRequest, state: ManagedBirthState) -> ManagedBirthService:
    writes = birth_writer(request)
    fleet = fixture_fleet(request.home / "state")
    _ = provision(writes, state.config, state.registry, home=request.home, user_home=request.home)
    allocated = iter((_DISCARDED, _CLAIMED))
    return ManagedBirthService(
        state,
        writes,
        fleet,
        alone_alias_at_birth(fleet),
        lambda: datetime(2026, 12, 22, tzinfo=UTC),
        lambda: next(allocated),
        _ignore,
        asyncio.Event(),
    )


async def test_a_claimed_session_gets_one_agent_that_reopens_attached(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    workspaces = tmp_path / "child-workspaces"
    workspaces.mkdir(mode=0o700)
    state = _boot(request, workspaces)
    store = BridgeIdentityStore(
        state.registry.database, False, lambda: "seed", nullcontext(), lambda: "token"
    )

    def claimed() -> UUID | None:
        held = store.claimed(_SESSION)
        return None if held is None else held.agent_uuid

    def fail(_conn: Connection, _agent: UUID) -> None:
        raise RuntimeError("fixture binding failure")

    claim = partial(
        _births(request, state).claim_session,
        harness=Harness.CODEX,
        label=_SESSION.label,
        claimed=claimed,
    )
    with pytest.raises(RuntimeError, match="fixture binding failure"):
        _ = await claim(bind=fail)
    assert claimed() is None and not list(workspaces.iterdir())

    def bind(conn: Connection, agent: UUID) -> None:
        store.bind(conn, agent, _SESSION)

    assert await asyncio.gather(claim(bind=bind), claim(bind=bind)) == [
        (_CLAIMED, True),
        (_CLAIMED, False),
    ]

    restarted = _boot(request, workspaces)
    provisioned = provision(
        birth_writer(request),
        restarted.config,
        restarted.registry,
        home=request.home,
        user_home=request.home,
    )
    assert _CLAIMED in provisioned.local_agents
    assert provisioned.bridge_agents == {_CLAIMED}


async def test_a_claim_that_may_be_committed_keeps_the_workspace_of_its_agent(
    tmp_path: Path,
) -> None:
    request, _ = birth_fixture(tmp_path)
    workspaces = tmp_path / "child-workspaces"
    workspaces.mkdir(mode=0o700)
    state = _boot(request, workspaces)
    store = BridgeIdentityStore(
        state.registry.database, False, lambda: "seed", nullcontext(), lambda: "token"
    )

    def claimed() -> UUID | None:
        held = store.claimed(_SESSION)
        return None if held is None else held.agent_uuid

    claim = partial(
        _births(request, state).claim_session,
        harness=Harness.CODEX,
        label=_SESSION.label,
        claimed=claimed,
        bind=lambda conn, agent: store.bind(conn, agent, _SESSION),
    )
    with commit_that_raises(state.registry.database), pytest.raises(OperationalError):
        _ = await claim()

    # The next claim finds the session bound, so nothing creates the directory again.
    assert await claim() == (_DISCARDED, False)
    assert state.registry.workspaces[_DISCARDED].is_dir()


async def test_a_repeated_claim_opens_no_database_on_the_event_loop(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    workspaces = tmp_path / "child-workspaces"
    workspaces.mkdir(mode=0o700)
    state = _boot(request, workspaces)
    registry = state.registry
    claim = session_claims(
        BridgeIdentityStore(
            registry.database, False, lambda: "seed", nullcontext(), lambda: "token"
        ),
        _births(request, state),
        alias_for=lambda _agent: None,
        workspaces=registry.workspaces,
        loaded=lambda _agent: True,
        notify=lambda _agent: None,
    )
    first = await claim(_SESSION)
    # The database cannot be read right after the write.
    with on_commit(lambda database: database.chmod(0)):
        await asyncio.to_thread(registry.set_nested_under, _DISCARDED, _CLAIMED)
    registry.database.chmod(0o600)

    opened: list[str] = []
    watching = True

    def hook(event: str, args: tuple[object, ...]) -> None:
        if watching and event == "sqlite3.connect":
            try:
                _ = asyncio.get_running_loop()
            except RuntimeError:
                return
            opened.append(str(args[0]))

    # A hook cannot be taken out again.
    sys.addaudithook(hook)
    try:
        again = await claim(_SESSION)
    finally:
        watching = False

    assert again == first
    assert opened == []
