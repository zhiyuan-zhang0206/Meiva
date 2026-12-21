import asyncio
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import Harness
from base.host.atomic_io import write_text_atomic
from meiva.support.context import AgentIdentity, MeivaContext
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    ManagedBirthState,
    configure_birth,
    prepare_managed_birth,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    ManagedBirthFacts,
    MeivaHarnessProfile,
    RouteConfig,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.agent_numbers import (
    AgentNumberStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    build_local_birth_profiles,
    harness_config,
    linked_file_policy,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import provision
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    route_row,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import (
    RegistryConflictError,
    upsert_rows,
)
from meiva_meta_harness.agent_host.lifecycle.instance import AlreadyRunningError, HeldInstanceLock
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    birth_fixture,
    birth_writer,
    fixture_registry,
)
from meiva_meta_harness.domain.inbox.host_write import PrincipalNotAuthorizedError
from meiva_meta_harness.domain.peer_contract.trust import AgentNumbering, PeerContractError
from meiva_meta_harness.host.host_bootstrap import meiva_token_file
from meiva_meta_harness.storage.schemas.host import HOST_DB

_BIRTH_AGENT = UUID("0190a000-0000-7000-8000-000000000003")
_RETRY_AGENT = UUID("0190a000-0000-7000-8000-000000000004")


def _commit(path: Path, body: str) -> None:
    write_text_atomic(path, body, encoding="utf-8", mode=0o600, sync_parent=True)


def test_linked_file_policy_accepts_workspace_under_the_antigravity_account_home(
    tmp_path: Path,
) -> None:
    account = tmp_path.resolve()
    request, agent = birth_fixture(account)
    original = read_config(request.config, home=request.home)
    profile = MeivaHarnessProfile(thread_id=42, delivery="prefix")
    config = HostConfig.model_validate(
        {
            **original.model_dump(),
            "meiva_harness_executable": account / "bin" / "meiva-agent-runtime",
            "agents": [
                {
                    **agent.model_dump(),
                    "harness": Harness.MEIVA,
                    "model": "gpt-5.4",
                    "meiva_harness": profile,
                }
            ],
        }
    )
    assert config.workspace_root is None
    workspace = account / ".meiva" / "workspaces" / "405"
    report = workspace / "reports" / "summary.md"
    report.parent.mkdir(parents=True)
    _ = report.write_text("Local fixture")

    policy = linked_file_policy(config, request.home, account, request.config, darwin=False)
    assert policy.target(workspace, "./reports/summary.md") == report
    for private in (
        meiva_token_file(request.home),
        request.config,
        request.home / ".claude" / "settings.txt",
        account / ".gemini" / "antigravity-cli" / "account.txt",
        request.home / "state" / "runtime.txt",
    ):
        with pytest.raises(ValueError, match="unavailable"):
            _ = policy.target(workspace, private.as_uri())


@pytest.mark.parametrize("node_opt_in", [False, True])
def test_external_provider_permissions_follow_the_node_setting(
    tmp_path: Path, node_opt_in: bool
) -> None:
    request, agent = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    assert node.harness_skip_permissions is False
    configured = HostConfig.model_validate(
        {
            **node.model_dump(),
            "harness_skip_permissions": node_opt_in,
            "agents": [agent.model_dump()],
        }
    )
    options = harness_config(
        configured,
        request.home,
        configured.agents[0],
        {"HOME": str(tmp_path)},
        parent_environ={"HOME": str(tmp_path)},
        user_home=tmp_path,
        meiva_home=tmp_path,
    )
    assert options.harness_skip_permissions is node_opt_in


def test_subscription_account_aliases_are_a_closed_provider_map(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    bootstrap = node.model_dump(mode="python")
    valid = HostConfig.model_validate(
        {**bootstrap, "subscription_account_aliases": {"claude": "fixture"}}
    )
    assert valid.subscription_account_aliases == {"claude": "fixture"}
    with pytest.raises(ValidationError, match="Subscription account aliases cannot start"):
        HostConfig.model_validate(
            {**bootstrap, "subscription_account_aliases": {"claude": "host-conflict"}}
        )
    with pytest.raises(ValidationError, match="literal_error"):
        HostConfig.model_validate(
            {**bootstrap, "subscription_account_aliases": {"unknown": "fixture"}}
        )
    with pytest.raises(ValidationError, match="extra_forbidden"):
        HostConfig.model_validate({**bootstrap, "claude_balance_source": {"account": "fixture"}})


@pytest.mark.parametrize(
    ("overlap", "failure"),
    [
        (True, "overlaps an existing Agent workspace"),
        (False, None),
    ],
)
def test_local_birth_profiles_build_from_executables_and_workspace_root(
    tmp_path: Path, overlap: bool, failure: str | None
) -> None:
    request, agent = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    workspace = agent.workspace if overlap else request.workspace_root
    workspace.chmod(0o700)
    executable = Path("/usr/bin/false").resolve()
    configured = node.model_copy(
        update={
            "claude": executable,
            "codex": executable,
            "antigravity": executable,
            "workspace_root": workspace,
            "enable_sdk": True,
        }
    )
    if failure is not None:
        with pytest.raises(ValueError, match=failure):
            _ = prepare_managed_birth(
                configured,
                registry=fixture_registry(request.home),
                meiva_home=tmp_path,
            )
        return

    state = prepare_managed_birth(
        configured, registry=fixture_registry(request.home), meiva_home=tmp_path
    )
    assert state is not None
    expected_profiles = build_local_birth_profiles(
        configured, home=request.home, meiva_home=tmp_path
    )
    assert state.profiles == expected_profiles
    assert tuple(profile.harness for profile in state.profiles) == (
        Harness.CLAUDE_CODE,
        Harness.CODEX,
        Harness.ANTIGRAVITY,
    )


def test_managed_workspace_root_matches_the_context_meiva_home(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    meiva_home = tmp_path / "meiva-data"
    config = read_config(request.config, home=request.home).model_copy(
        update={"workspace_root": None, "codex": Path("/usr/bin/false"), "enable_sdk": True}
    )
    state = prepare_managed_birth(
        config, registry=fixture_registry(request.home), meiva_home=meiva_home
    )
    assert state is not None
    context = MeivaContext(
        identity=AgentIdentity(17, True),
        host_home=request.home,
        meiva_home=meiva_home,
        user_home=tmp_path / "account",
    )
    assert context.host_home != context.meiva_home
    assert state.profiles[0].workspace_root == context.agent_workspace(17).parent
    assert state.profiles[0].workspace_root == meiva_home / "workspaces"


def test_meiva_harness_profile_has_no_per_agent_credential_source(tmp_path: Path) -> None:
    assert MeivaHarnessProfile(thread_id=42, delivery="prefix").thread_id == 42
    with pytest.raises(ValidationError):
        _ = MeivaHarnessProfile.model_validate(
            {"thread_id": 42, "delivery": "prefix", "key_file": str(tmp_path / "key")}
        )
    with pytest.raises(ValidationError):
        _ = MeivaHarnessProfile.model_validate(
            {"thread_id": 42, "delivery": "prefix", "model_credentials_from_runner": True}
        )


def _fail_birth_once_on_a_remote_route(
    request: BirthRequest,
    old_agent: AgentConfig,
    registry: HostRegistry,
    allocate: Callable[[], UUID],
) -> None:
    """Make the first birth fail on a conflicting route, then clear it."""
    blocker = route_row(RouteConfig(agent=_BIRTH_AGENT, host_node="air"))
    with registry.write() as conn:
        _ = upsert_rows(conn, (blocker,), recorded_at="2026-12-17T00:00:00+00:00")
    with pytest.raises(RegistryConflictError, match="registered as a remote route"):
        _ = configure_birth(request, allocate_agent=allocate, registry=registry)
    assert read_config(request.config, home=request.home).agents == [old_agent]
    assert set(request.workspace_root.iterdir()) == {old_agent.workspace}
    with registry.write() as conn:
        _ = conn.execute("DELETE FROM host_agent_registry WHERE agent_uuid = ?", (blocker.agent,))


def test_failed_birth_discards_its_workspace_and_retry_creates_a_new_agent(
    tmp_path: Path,
) -> None:
    request, old_agent = birth_fixture(tmp_path)
    allocated: list[UUID] = []
    ids = iter((_BIRTH_AGENT, _RETRY_AGENT))

    def allocate() -> UUID:
        agent = next(ids)
        allocated.append(agent)
        return agent

    registry = fixture_registry(request.home)
    config_before = request.config.read_bytes()
    _fail_birth_once_on_a_remote_route(request, old_agent, registry, allocate)
    result = configure_birth(request, allocate_agent=allocate, registry=registry)
    assert result.workspace != old_agent.workspace
    assert result.route.agent == _RETRY_AGENT
    assert allocated == [_BIRTH_AGENT, _RETRY_AGENT]

    config = read_config(request.config, home=request.home)
    assert config.agents[0] == old_agent
    assert len(config.agents) == 2
    assert config.routes == []
    assert set(request.workspace_root.iterdir()) == {result.workspace, old_agent.workspace}
    assert request.config.read_bytes() == config_before
    assert not (request.home / "state" / "births").exists()
    with registry.write() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = 'host_birth_reservations'"
            ).fetchone()
            is None
        )


def test_birth_starts_and_reopens_under_normal_provisioning(tmp_path: Path) -> None:
    request, old_agent = birth_fixture(tmp_path)
    result = configure_birth(
        request, allocate_agent=lambda: _BIRTH_AGENT, registry=fixture_registry(request.home)
    )
    config = read_config(request.config, home=request.home)
    writes = birth_writer(request, config)
    active = provision(writes, config, home=request.home, user_home=request.home).local_agents
    active_restarted = provision(
        writes,
        read_config(request.config, home=request.home),
        home=request.home,
        user_home=request.home,
    ).local_agents
    assert active == active_restarted == {old_agent.agent, _BIRTH_AGENT}
    place = writes.read_route_snapshot(_BIRTH_AGENT)
    assert place.host_node == result.route.host_node


def test_birth_rejects_an_identity_already_configured_with_different_settings(
    tmp_path: Path,
) -> None:
    request, old_agent = birth_fixture(tmp_path)
    registry = fixture_registry(request.home)
    first = configure_birth(request, allocate_agent=lambda: _BIRTH_AGENT, registry=registry)
    with pytest.raises(RegistryConflictError, match="already configured differently"):
        _ = configure_birth(
            request,
            allocate_agent=lambda: _BIRTH_AGENT,
            registry=registry,
        )
    assert set(request.workspace_root.iterdir()) == {old_agent.workspace, first.workspace}


def test_birth_requires_daemon_instance_lock(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    lock = HeldInstanceLock(request.home)
    try:
        with pytest.raises(AlreadyRunningError):
            _ = configure_birth(
                request,
                allocate_agent=lambda: _BIRTH_AGENT,
                registry=fixture_registry(request.home),
            )
    finally:
        lock.close()


@pytest.mark.parametrize(
    "field", ["initial_session_id", "forward_resume_registry", "codex_workspace_tools"]
)
def test_birth_configuration_rejects_legacy_external_session_hint(
    tmp_path: Path, field: str
) -> None:
    _, entry = birth_fixture(tmp_path.resolve())
    with pytest.raises(ValidationError, match="extra_forbidden"):
        _ = AgentConfig.model_validate({**entry.model_dump(), field: "legacy"})


def test_default_external_provider_home_resolves_symlinked_gemini(tmp_path: Path) -> None:
    target_gemini = tmp_path / "providers" / "agy" / ".gemini"
    target_gemini.mkdir(parents=True)
    user_home = tmp_path / "user-home"
    user_home.mkdir()
    (user_home / ".gemini").symlink_to(target_gemini)
    assert (
        HostConfig.default_external_provider_home("antigravity", user_home)
        == (tmp_path / "providers" / "agy").resolve()
    )

    plain_home = tmp_path / "plain-home"
    (plain_home / ".gemini").mkdir(parents=True)
    assert HostConfig.default_external_provider_home("antigravity", plain_home) == plain_home


def _managed_birth_state(
    root: Path,
    *,
    numbering: AgentNumbering | None,
    with_managed_child: bool = False,
    with_profiles: bool = True,
) -> tuple[BirthRequest, ManagedBirthState, AgentConfig]:
    root.mkdir(parents=True, exist_ok=True)
    request, parent = birth_fixture(root)
    workspace = root / "child-workspaces"
    workspace.mkdir(mode=0o700)
    node = read_config(request.config, home=request.home).model_copy(
        update={
            "agent_numbering": numbering,
            "codex": Path("/usr/bin/false").resolve(),
            "workspace_root": workspace,
            "enable_sdk": True,
        }
    )
    registry = fixture_registry(request.home)
    prepared = prepare_managed_birth(node, registry=registry, meiva_home=request.home)
    assert prepared is not None
    config = prepared.config
    if with_managed_child:
        child_ws = workspace / str(_BIRTH_AGENT)
        child_ws.mkdir(mode=0o700)
        child = AgentConfig(
            agent=_BIRTH_AGENT,
            workspace=child_ws,
            activate=True,
            harness=Harness.CODEX,
            model="m",
            host_node=config.node,
            managed_birth=ManagedBirthFacts(
                parent=parent.agent,
                alias=101,
                label="child",
                display_to_user=False,
            ),
        )
        config = HostConfig.model_validate(
            {**config.model_dump(exclude_unset=True), "agents": [*config.agents, child]}
        )
    profiles = prepared.profiles if with_profiles else ()
    return request, ManagedBirthState(config, profiles, registry), parent


def _make_birth_service(
    request: BirthRequest,
    state: ManagedBirthState,
    *,
    stopping: asyncio.Event | None = None,
) -> ManagedBirthService:
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)

    async def noop_register(_entry: AgentConfig) -> None:
        return None

    return ManagedBirthService(
        state,
        writes,
        provisioned.aliases,
        lambda: datetime(2026, 12, 21, tzinfo=UTC),
        lambda: _BIRTH_AGENT,
        noop_register,
        asyncio.Event() if stopping is None else stopping,
    )


def test_managed_birth_service_fails_closed_without_numbering_when_head_exists(
    tmp_path: Path,
) -> None:
    request, state, _ = _managed_birth_state(tmp_path, numbering=None)
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    numbering = AgentNumbering("a" * 64, 100, (("mini", 0),))
    with HOST_DB.write(writes.node.host_db, darwin=writes.node.darwin, timeout_s=2) as conn:
        AgentNumberStore(state.config.node, numbering).initialize(conn)

    async def noop_register(_entry: AgentConfig) -> None:
        return None

    with pytest.raises(PeerContractError, match="durable Agent numbering state"):
        _ = ManagedBirthService(
            state,
            writes,
            provisioned.aliases,
            lambda: datetime(2026, 12, 21, tzinfo=UTC),
            lambda: _BIRTH_AGENT,
            noop_register,
            asyncio.Event(),
        )


def test_managed_birth_service_fails_closed_without_numbering_when_managed_child_exists(
    tmp_path: Path,
) -> None:
    request, state, _ = _managed_birth_state(tmp_path, numbering=None, with_managed_child=True)
    with pytest.raises(PeerContractError, match="managed children"):
        _ = _make_birth_service(request, state)


async def test_managed_birth_service_distinguishes_unauthorized_from_unavailable(
    tmp_path: Path,
) -> None:
    spawn = SpawnAgent(model="child-model", label="worker")
    unknown = UUID(int=5)
    request, state, parent = _managed_birth_state(tmp_path / "no-numbering", numbering=None)
    birth = _make_birth_service(request, state)
    assert not birth.allows_parent(parent.agent)
    assert not birth.permits_spawn(parent.agent, spawn)
    with pytest.raises(PrincipalNotAuthorizedError):
        _ = await birth.create_child(unknown, spawn, nullcontext)
    with pytest.raises(PrincipalNotAuthorizedError):
        _ = birth.authorize_remote_spawn(unknown, spawn)
    with pytest.raises(RuntimeError, match="agent numbering is not configured"):
        _ = await birth.create_child(parent.agent, spawn, nullcontext)
    with pytest.raises(RuntimeError, match="agent numbering is not configured"):
        _ = birth.authorize_remote_spawn(parent.agent, spawn)
    with pytest.raises(RuntimeError, match="agent numbering is not configured"):
        _ = await birth.create_external_child(spawn, spawner=parent.agent)

    numbering = AgentNumbering("a" * 64, 100, (("mini", 0),))
    stop_event = asyncio.Event()
    stop_event.set()
    stop_request, stop_state, stop_parent = _managed_birth_state(
        tmp_path / "stopping", numbering=numbering
    )
    stopping_birth = _make_birth_service(stop_request, stop_state, stopping=stop_event)
    assert not stopping_birth.allows_parent(stop_parent.agent)
    assert not stopping_birth.permits_spawn(stop_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="Host is stopping"):
        _ = await stopping_birth.create_child(stop_parent.agent, spawn, nullcontext)
    with pytest.raises(RuntimeError, match="Host is stopping"):
        _ = stopping_birth.authorize_remote_spawn(stop_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="Host is stopping"):
        _ = await stopping_birth.create_external_child(spawn, spawner=stop_parent.agent)

    empty_request, empty_state, empty_parent = _managed_birth_state(
        tmp_path / "no-profiles", numbering=numbering, with_profiles=False
    )
    empty_birth = _make_birth_service(empty_request, empty_state)
    assert not empty_birth.allows_parent(empty_parent.agent)
    assert not empty_birth.permits_spawn(empty_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="no local child birth harnesses are configured"):
        _ = await empty_birth.create_child(empty_parent.agent, spawn, nullcontext)
    with pytest.raises(RuntimeError, match="no local child birth harnesses are configured"):
        _ = empty_birth.authorize_remote_spawn(empty_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="no local child birth harnesses are configured"):
        _ = await empty_birth.create_external_child(spawn, spawner=empty_parent.agent)
