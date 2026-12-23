import asyncio
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveHostModel
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.host.atomic_io import write_text_atomic
from base.host.env.processes import ProcessHomes
from base.paths import workspaces_root
from meiva.support.context import MeivaContext
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from meiva_meta_harness.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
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
    MeivaHarnessProfile,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    RuntimeStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    CheckModel,
    InputSettings,
    build_local_birth_profiles,
    harness_config,
    linked_file_policy,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import provision
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import (
    RegistryConflictError,
    read_stored_registry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import LocalRoutes
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.birth_workers import BirthWorkers
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import (
    HostProcess,
    MeivaHarnessConfigs,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.meiva_harness import (
    meiva_harness_configs,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import QueueWake
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    WorkerIdentity,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.lifecycle.instance import AlreadyRunningError, HeldInstanceLock
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    alone_alias_at_birth,
    birth_fixture,
    birth_writer,
    fixture_fleet,
    fixture_registry,
    managed_birth_state,
)
from meiva_meta_harness.domain.inbox.host_write import (
    EmptyMessageError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.to_user.host_workspace import HostWorkspaceRead
from meiva_meta_harness.host.host_bootstrap import meiva_token_file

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
    workspace = account / ".meiva" / "workspaces" / "305"
    report = workspace / "reports" / "summary.md"
    report.parent.mkdir(parents=True)
    _ = report.write_text("Local fixture")

    policy = linked_file_policy(config, request.home, account, request.config, darwin=False)
    assert policy.target(workspace, "./reports/summary.md") == report
    for readable in (
        meiva_token_file(request.home),
        request.config,
        request.home / ".claude" / "settings.txt",
        account / ".gemini" / "antigravity-cli" / "account.txt",
        request.home / "state" / "runtime.txt",
    ):
        assert policy.target(workspace, readable.as_uri()) == readable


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
        user_home=tmp_path,
        meiva_home=tmp_path,
        input_settings=InputSettings(None, 0),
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
            "meiva_harness_executable": executable,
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
        Harness.MEIVA,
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
        host_home=request.home,
        meiva_home=meiva_home,
        user_home=tmp_path / "account",
    )
    assert context.host_home != context.meiva_home
    assert state.profiles[0].workspace_root == workspaces_root(home=meiva_home)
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


def _fail_birth_once_on_a_taken_identity(
    request: BirthRequest,
    old_agent: AgentConfig,
    registry: HostRegistry,
    allocate: Callable[[], UUID],
) -> None:
    """Make the first birth fail on an identity that is already configured, then clear it."""
    blocker = AgentConfig(agent=_BIRTH_AGENT, workspace=old_agent.workspace, activate=False)
    registry.register(blocker)
    with pytest.raises(RegistryConflictError, match="already configured differently"):
        _ = configure_birth(request, allocate_agent=allocate, registry=registry)
    assert read_config(request.config, home=request.home).agents == [old_agent, blocker]
    assert set(request.workspace_root.iterdir()) == {old_agent.workspace}
    with registry.write() as conn:
        _ = conn.execute(
            "DELETE FROM host_agent_registry WHERE agent_uuid = ?", (str(_BIRTH_AGENT),)
        )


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
    _fail_birth_once_on_a_taken_identity(request, old_agent, registry, allocate)
    result = configure_birth(request, allocate_agent=allocate, registry=registry)
    assert result.workspace != old_agent.workspace
    assert result.agent == _RETRY_AGENT
    assert allocated == [_BIRTH_AGENT, _RETRY_AGENT]

    config = read_config(request.config, home=request.home)
    assert config.agents[0] == old_agent
    assert len(config.agents) == 2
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
    _ = fixture_fleet(request.home / "state")
    active = provision(writes, config, home=request.home, user_home=request.home).local_agents
    active_restarted = provision(
        writes,
        read_config(request.config, home=request.home),
        home=request.home,
        user_home=request.home,
    ).local_agents
    assert active == active_restarted == {old_agent.agent, _BIRTH_AGENT}
    assert result.agent == _BIRTH_AGENT and writes.hosts(_BIRTH_AGENT)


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


def test_antigravity_provider_home_is_user_home_even_when_gemini_is_a_symlink(
    tmp_path: Path,
) -> None:
    target_gemini = tmp_path / "providers" / "antigravity" / ".gemini"
    target_gemini.mkdir(parents=True)
    user_home = tmp_path / "user-home"
    user_home.mkdir()
    (user_home / ".gemini").symlink_to(target_gemini)
    assert HostConfig.default_external_provider_home("antigravity", user_home) == user_home


def _make_birth_service(
    request: BirthRequest,
    state: ManagedBirthState,
    *,
    stopping: asyncio.Event | None = None,
    check_model: CheckModel | None = None,
    current_harness: Callable[[UUID], Harness | None] | None = None,
) -> ManagedBirthService:
    writes = birth_writer(request, state.config)
    fleet = fixture_fleet(request.home / "state")
    _ = provision(writes, state.config, home=request.home, user_home=request.home)

    async def noop_register(_entry: AgentConfig) -> None:
        return None

    return ManagedBirthService(
        state,
        writes,
        fleet,
        alone_alias_at_birth(fleet),
        lambda: datetime(2026, 12, 21, tzinfo=UTC),
        lambda: _BIRTH_AGENT,
        noop_register,
        asyncio.Event() if stopping is None else stopping,
        check_model=check_model,
        current_harness=current_harness,
    )


async def test_managed_birth_service_distinguishes_unauthorized_from_unavailable(
    tmp_path: Path,
) -> None:
    spawn = SpawnAgent(model="child-model", label="worker")
    unknown = UUID(int=5)
    request, state, _ = managed_birth_state(tmp_path / "unknown-caller")
    birth = _make_birth_service(request, state)
    with pytest.raises(PrincipalNotAuthorizedError):
        _ = await birth.create_child(unknown, spawn)
    with pytest.raises(PrincipalNotAuthorizedError):
        _ = birth.authorize_remote_spawn(unknown, spawn)

    stop_event = asyncio.Event()
    stop_event.set()
    stop_request, stop_state, stop_parent = managed_birth_state(tmp_path / "stopping")
    stopping_birth = _make_birth_service(stop_request, stop_state, stopping=stop_event)
    assert not stopping_birth.allows_parent(stop_parent.agent)
    assert not stopping_birth.permits_spawn(stop_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="Host is stopping"):
        _ = await stopping_birth.create_child(stop_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="Host is stopping"):
        _ = stopping_birth.authorize_remote_spawn(stop_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="Host is stopping"):
        _ = await stopping_birth.create_external_child(spawn, spawner=stop_parent.agent)

    empty_request, empty_state, empty_parent = managed_birth_state(
        tmp_path / "no-profiles", with_profiles=False
    )
    empty_birth = _make_birth_service(empty_request, empty_state)
    assert not empty_birth.allows_parent(empty_parent.agent)
    assert not empty_birth.permits_spawn(empty_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="no local child birth harnesses are configured"):
        _ = await empty_birth.create_child(empty_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="no local child birth harnesses are configured"):
        _ = empty_birth.authorize_remote_spawn(empty_parent.agent, spawn)
    with pytest.raises(RuntimeError, match="no local child birth harnesses are configured"):
        _ = await empty_birth.create_external_child(spawn, spawner=empty_parent.agent)


async def test_a_blank_prompt_is_refused_before_the_birth(tmp_path: Path) -> None:
    request, state, parent = managed_birth_state(tmp_path)
    birth = _make_birth_service(request, state)
    spawn = SpawnAgent(model="child-model", label="worker", prompt=" \n")
    with pytest.raises(EmptyMessageError):
        _ = await birth.create_child(parent.agent, spawn)
    with pytest.raises(EmptyMessageError):
        _ = await birth.create_external_child(spawn, spawner=parent.agent)
    with pytest.raises(EmptyMessageError):
        _ = birth.authorize_remote_spawn(parent.agent, spawn)
    assert not (request.home / str(_BIRTH_AGENT)).exists()


@dataclass(frozen=True, slots=True)
class _FakeProcess:
    config: HostConfig


class _IdleDelivery:
    async def run_inbox(self, _agent: UUID, _wake: asyncio.Event, stop: asyncio.Event) -> None:
        _ = await stop.wait()


async def _assert_child_workspace_reads(routes: LocalRoutes, agent: UUID, workspace: Path) -> None:
    doc_body = json.dumps({"agent": str(agent), "kind": "to-user"}).encode()
    status_code, raw, _ = await routes.apply_user("workspace_document", agent, doc_body)
    assert status_code == 200
    assert json.loads(raw) == {"content": None, "modified_at": None}

    _ = (workspace / "to_user.md").write_text("# Fresh child", encoding="utf-8")
    _ = (workspace / "STATUS.md").write_text("ready", encoding="utf-8")

    status_code, raw, _ = await routes.apply_user("workspace_document", agent, doc_body)
    assert status_code == 200
    doc_payload = cast(dict[str, object], json.loads(raw))
    assert doc_payload["content"] == "# Fresh child"
    assert doc_payload["modified_at"] is not None

    list_body = HostWorkspaceRead(agent=agent, mode="list").model_dump_json().encode()
    status_code, raw, _ = await routes.apply_user("workspace_files", agent, list_body)
    assert status_code == 200
    listing = cast(dict[str, list[dict[str, object]]], json.loads(raw))
    assert [item["name"] for item in listing["entries"]] == ["STATUS.md", "to_user.md"]

    content_body = (
        HostWorkspaceRead(agent=agent, mode="content", path="STATUS.md").model_dump_json().encode()
    )
    status_code, raw, _ = await routes.apply_user("workspace_files", agent, content_body)
    assert status_code == 200
    assert cast(dict[str, object], json.loads(raw))["content"] == "ready"


async def test_birth_workers_register_workspace_for_live_document_and_file_reads(
    tmp_path: Path,
) -> None:
    request, state, parent = managed_birth_state(tmp_path)
    writes = birth_writer(request, state.config)
    fleet = fixture_fleet(request.home / "state")
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    roster: dict[UUID, Harness] = {parent.agent: parent.harness}
    worker_identities: dict[UUID, WorkerIdentity] = {}
    workspaces: dict[UUID, Path] = {parent.agent: parent.workspace}
    active: set[UUID] = set(provisioned.local_agents)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    clock = Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)

    def adapter(configs: Mapping[UUID, HostHarnessConfig]) -> HostHarnessAdapter:
        return HostHarnessAdapter(
            cast("dict[UUID, HostHarnessConfig]", configs),
            writes,
            clock=clock,
            input_context=input_context(writes, clock),
        )

    def external_settings(entry: AgentConfig) -> HostHarnessConfig:
        return HostHarnessConfig(
            entry.harness,
            entry.workspace,
            {"HOME": str(request.home)},
            Path("/usr/bin/false"),
            request.home / "provider",
            meiva_home=request.home,
            settings=prompt_settings(),
        )

    harness = RuntimeHarnesses(
        RuntimeStore(writes, state.config), adapter({}), {}, external_settings, adapter, clock
    )
    delivery = _IdleDelivery()
    routes = LocalRoutes(
        writes,
        cast(DeliveryService, delivery),
        roster,
        OriginPrincipal("user:fixture"),
        alias_for=fleet.alias,
        workspaces=workspaces,
        linked_files=linked_file_policy(
            state.config, request.home, request.home, request.config, darwin=False
        ),
    )

    async with asyncio.TaskGroup() as tasks:
        workers = BirthWorkers(
            tasks=tasks,
            process=cast(HostProcess, _FakeProcess(config=state.config)),
            home=request.home,
            writes=writes,
            stop=stop,
            active=active,
            inbox=QueueWake(loop),
            harness=harness,
            delivery_service=cast(DeliveryService, delivery),
            roster=roster,
            workers=worker_identities,
            workspaces=workspaces,
            bridge_agents=set(),
        )
        service = ManagedBirthService(
            state,
            writes,
            fleet,
            alone_alias_at_birth(fleet),
            lambda: datetime(2026, 12, 21, tzinfo=UTC),
            lambda: _BIRTH_AGENT,
            workers.register,
            stop,
            active=active,
        )
        _ = await service.create_child(
            parent.agent, SpawnAgent(model="child-model", label="fresh-child")
        )
        assert _BIRTH_AGENT in active
        assert _BIRTH_AGENT in roster
        assert worker_identities[_BIRTH_AGENT].parent == parent.agent
        assert _BIRTH_AGENT in harness.settings
        await _assert_child_workspace_reads(routes, _BIRTH_AGENT, workspaces[_BIRTH_AGENT])
        stop.set()


_MEIVA_MODEL = "claude-opus-5-5"


def _meiva_launches(request: BirthRequest, state: ManagedBirthState) -> MeivaHarnessConfigs:
    homes = ProcessHomes(request.home, request.home, request.home)

    def build(entry: AgentConfig) -> MeivaHarnessConfig | None:
        return meiva_harness_configs(
            state.config.model_copy(update={"agents": [entry]}),
            homes=homes,
            environment={},
            credentials_uid=os.geteuid(),
            darwin=False,
        ).get(entry.agent)

    return MeivaHarnessConfigs(build)


def _no_external_settings(entry: AgentConfig) -> HostHarnessConfig:
    raise AssertionError(f"Meiva Agent {entry.agent} must not build an external CLI profile")


async def test_user_created_meiva_agent_runs_live_and_reopens_after_restart(
    tmp_path: Path,
) -> None:
    request, state, parent = managed_birth_state(
        tmp_path, meiva_harness_executable=Path("/usr/bin/false").resolve()
    )
    writes = birth_writer(request, state.config)
    fleet = fixture_fleet(request.home / "state")
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    clock = Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)
    harness = RuntimeHarnesses(
        RuntimeStore(writes, state.config),
        HostHarnessAdapter({}, writes, clock=clock, input_context=input_context(writes, clock)),
        {},
        _no_external_settings,
        lambda settings: HostHarnessAdapter(
            settings, writes, clock=clock, input_context=input_context(writes, clock)
        ),
        clock,
    )
    launches = _meiva_launches(request, state)
    harness.prepare_meiva_harness = launches.prepare
    roster: dict[UUID, Harness] = {parent.agent: parent.harness}
    active: set[UUID] = set(provisioned.local_agents)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    delivery = _IdleDelivery()

    async with asyncio.TaskGroup() as tasks:
        workers = BirthWorkers(
            tasks=tasks,
            process=cast(HostProcess, _FakeProcess(config=state.config)),
            home=request.home,
            writes=writes,
            stop=stop,
            active=active,
            inbox=QueueWake(loop),
            harness=harness,
            delivery_service=cast(DeliveryService, delivery),
            roster=roster,
            workers={},
            workspaces={parent.agent: parent.workspace},
            bridge_agents=set(),
        )
        service = ManagedBirthService(
            state,
            writes,
            fleet,
            alone_alias_at_birth(fleet),
            lambda: datetime(2026, 12, 22, tzinfo=UTC),
            lambda: _BIRTH_AGENT,
            workers.register,
            stop,
            active=active,
        )
        entry, _ = await service.create_user_agent(
            harness=Harness.MEIVA,
            model=_MEIVA_MODEL,
            reasoning_effort="high",
            label="  Web Meiva  ",
        )
        assert entry.harness is Harness.MEIVA
        assert entry.meiva_harness == MeivaHarnessProfile(delivery="prefix")
        assert entry.label == "Web Meiva"
        assert _BIRTH_AGENT in active
        assert roster[_BIRTH_AGENT] is Harness.MEIVA
        assert harness.active_harness(_BIRTH_AGENT) is Harness.MEIVA
        assert harness.models[_BIRTH_AGENT] == LiveHostModel(
            model=_MEIVA_MODEL, reasoning_effort="high"
        )
        assert _BIRTH_AGENT not in harness.settings
        launch = launches.configs[_BIRTH_AGENT]
        assert (launch.thread_id, launch.workspace, launch.model) == (
            str(entry.agent),
            entry.workspace,
            _MEIVA_MODEL,
        )
        assert launch.label == "Web Meiva"
        assert MeivaHarnessSessions(
            launches.configs.get, writes, clock=clock, input_context=input_context(writes, clock)
        ).configured(_BIRTH_AGENT)
        stop.set()

    assert state.registry.entry(_BIRTH_AGENT) == entry


async def test_sdk_child_birth_on_the_meiva_harness_threads_by_its_uuid(
    tmp_path: Path,
) -> None:
    request, state, parent = managed_birth_state(
        tmp_path, meiva_harness_executable=Path("/usr/bin/false").resolve()
    )
    birth = _make_birth_service(request, state)

    agent, _ = await birth.create_external_child(
        SpawnAgent(harness=Harness.MEIVA, model=_MEIVA_MODEL, label="sdk-child"),
        spawner=parent.agent,
    )

    child = state.registry.entry(agent)
    assert child is not None
    assert child.harness is Harness.MEIVA
    assert child.meiva_harness == MeivaHarnessProfile(delivery="prefix")
    assert child.meiva_thread_id == str(agent)
    assert child.label == "sdk-child"
    assert child.parent == parent.agent


@pytest.mark.parametrize("parent_harness", list(Harness))
async def test_a_spawn_without_a_harness_runs_on_its_parents_current_one(
    tmp_path: Path, parent_harness: Harness
) -> None:
    executable = Path("/usr/bin/false").resolve()
    request, original, parent = managed_birth_state(
        tmp_path,
        meiva_harness_executable=executable,
    )
    config = original.config.model_copy(update={"antigravity": executable})
    state = prepare_managed_birth(config, registry=original.registry, meiva_home=request.home)
    assert state is not None
    checked: list[tuple[Harness, str, str | None]] = []

    async def check_model(
        harness: Harness, model: str, effort: str | None
    ) -> tuple[str, str | None]:
        checked.append((harness, model, effort))
        return "canonical-model", effort

    # The registry still has the parent on Claude Code: it was switched after it was created.
    assert parent.harness is Harness.CLAUDE_CODE
    birth = _make_birth_service(
        request, state, check_model=check_model, current_harness={parent.agent: parent_harness}.get
    )
    spawn = SpawnAgent(model="gpt-6.3-astra", label="child")
    assert birth.authorize_remote_spawn(parent.agent, spawn).harness is parent_harness

    born, _alias = await birth.create_child(parent.agent, spawn)

    child = state.registry.entry(born)
    assert child is not None
    assert (child.harness, child.model) == (parent_harness, "canonical-model")
    assert checked == [(parent_harness, "gpt-6.3-astra", None)]


async def test_a_refused_model_creates_no_child(tmp_path: Path) -> None:
    request, state, parent = managed_birth_state(tmp_path)

    async def refuse(harness: Harness, model: str, effort: str | None) -> tuple[str, str | None]:
        raise ValueError(f"{harness.value} does not offer {model} at {effort}")

    birth = _make_birth_service(request, state, check_model=refuse)
    before = read_stored_registry(state.registry.database)
    with pytest.raises(ValueError, match="claude_code does not offer typo at None"):
        _ = await birth.create_child(parent.agent, SpawnAgent(model="typo", label="child"))
    with pytest.raises(ValueError, match="codex does not offer typo at high"):
        _ = await birth.create_user_agent(
            harness=Harness.CODEX, model="typo", reasoning_effort="high", label=None
        )
    with pytest.raises(ValueError, match="Machine mini has no antigravity harness configured"):
        _ = await birth.create_child(
            parent.agent, SpawnAgent(harness=Harness.ANTIGRAVITY, model="m", label="child")
        )
    assert read_stored_registry(state.registry.database) == before
