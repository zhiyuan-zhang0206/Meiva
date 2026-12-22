import asyncio
import json
import os
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import cast
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveHostModel
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.host.atomic_io import write_text_atomic
from base.host.env.processes import ProcessHomes
from meiva.support.context import AgentIdentity, MeivaContext
from meiva.support.host_sdk import SpawnAgent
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
    ManagedBirthFacts,
    MeivaHarnessProfile,
    RouteConfig,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.agent_numbers import (
    AgentNumberStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    RuntimeStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    build_local_birth_profiles,
    harness_config,
    linked_file_policy,
    select_birth_profile,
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
from meiva_meta_harness.agent_host.lifecycle.instance import AlreadyRunningError, HeldInstanceLock
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    birth_fixture,
    birth_writer,
    fixture_registry,
)
from meiva_meta_harness.domain.inbox.host_write import (
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.peer_contract.trust import AgentNumbering, PeerContractError
from meiva_meta_harness.domain.to_user.host_workspace import HostWorkspaceRead
from meiva_meta_harness.fleet.agents.agent_message_http import unconfigured_exchange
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


def test_antigravity_provider_home_is_user_home_even_when_gemini_is_a_symlink(
    tmp_path: Path,
) -> None:
    target_gemini = tmp_path / "providers" / "antigravity" / ".gemini"
    target_gemini.mkdir(parents=True)
    user_home = tmp_path / "user-home"
    user_home.mkdir()
    (user_home / ".gemini").symlink_to(target_gemini)
    assert HostConfig.default_external_provider_home("antigravity", user_home) == user_home


def _managed_birth_state(
    root: Path,
    *,
    numbering: AgentNumbering | None,
    with_managed_child: bool = False,
    with_profiles: bool = True,
    meiva_harness_executable: Path | None = None,
) -> tuple[BirthRequest, ManagedBirthState, AgentConfig]:
    root.mkdir(parents=True, exist_ok=True)
    request, parent = birth_fixture(root)
    workspace = root / "child-workspaces"
    workspace.mkdir(mode=0o700)
    node = read_config(request.config, home=request.home).model_copy(
        update={
            "agent_numbering": numbering,
            "codex": Path("/usr/bin/false").resolve(),
            "meiva_harness_executable": meiva_harness_executable,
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


# The host's gate waits forever, so a held gate freezes the event loop and the test with it. This
# one gives up instead: a deadlock is a `TimeoutError` at the coroutine that would have frozen.
class _BoundedGate:
    def __init__(self) -> None:
        self._lock = Lock()

    def __enter__(self) -> None:
        if not self._lock.acquire(timeout=1.5):
            raise TimeoutError("the commit gate is held by a birth that waits for this event loop")

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


async def test_a_birth_never_holds_the_commit_gate_across_the_event_loop(tmp_path: Path) -> None:
    numbering = AgentNumbering("a" * 64, 100, (("mini", 0),))
    request, state, parent = _managed_birth_state(tmp_path, numbering=numbering)
    opened = birth_writer(request, state.config)
    writes = replace(opened, node=replace(opened.node, commit_gate=_BoundedGate()))
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    loop = asyncio.get_running_loop()
    in_scope = asyncio.Event()
    contending = threading.Event()

    @contextmanager
    def caller_scope() -> Generator[None]:
        with writes.local_turn_transaction(parent.agent, write=False):
            _ = loop.call_soon_threadsafe(in_scope.set)
            yield

    # The birth allocates its Agent inside the scope, so it cannot finish before the contender runs.
    def allocate() -> UUID:
        assert contending.wait(timeout=5)
        return _BIRTH_AGENT

    async def noop_register(_entry: AgentConfig) -> None:
        return None

    async def contend_on_the_loop() -> None:
        _ = await in_scope.wait()
        contending.set()
        with writes.local_turn_transaction(parent.agent, write=False):
            pass

    birth = ManagedBirthService(
        state,
        writes,
        provisioned.aliases,
        lambda: datetime(2026, 12, 22, tzinfo=UTC),
        allocate,
        noop_register,
        asyncio.Event(),
    )
    spawn = SpawnAgent(harness=Harness.CODEX, model="child-model", label="worker")
    async with asyncio.TaskGroup() as tasks:
        child = tasks.create_task(birth.create_child(parent.agent, spawn, caller_scope))
        _ = tasks.create_task(contend_on_the_loop())

    (born,) = state.registry.managed_children()
    assert born.agent == _BIRTH_AGENT
    assert born.managed_birth is not None
    assert born.managed_birth.alias == child.result()


@dataclass(frozen=True, slots=True)
class _FakeProcess:
    config: HostConfig


@dataclass(frozen=True, slots=True)
class _FakeSettings:
    model: str | None


class _RecordingHarness:
    def __init__(self) -> None:
        self.registered: list[UUID] = []

    def prepare_birth(self, entry: AgentConfig) -> _FakeSettings:
        return _FakeSettings(model=entry.model)

    def register_birth(self, entry: AgentConfig, _settings: _FakeSettings) -> None:
        self.registered.append(entry.agent)


class _IdleDelivery:
    async def run_inbox(self, _agent: UUID, _wake: asyncio.Event, stop: asyncio.Event) -> None:
        _ = await stop.wait()


async def _assert_child_workspace_reads(routes: LocalRoutes, agent: UUID, workspace: Path) -> None:
    doc_body = json.dumps({"agent": str(agent), "kind": "to-user"}).encode()
    status_code, raw, _ = await routes.apply_user(
        "workspace_document", agent, doc_body, lambda _state: None
    )
    assert status_code == 200
    assert json.loads(raw) == {"content": None, "modified_at": None}

    _ = (workspace / "to_user.md").write_text("# Fresh child", encoding="utf-8")
    _ = (workspace / "STATUS.md").write_text("ready", encoding="utf-8")

    status_code, raw, _ = await routes.apply_user(
        "workspace_document", agent, doc_body, lambda _state: None
    )
    assert status_code == 200
    doc_payload = cast(dict[str, object], json.loads(raw))
    assert doc_payload["content"] == "# Fresh child"
    assert doc_payload["modified_at"] is not None

    list_body = HostWorkspaceRead(agent=agent, mode="list").model_dump_json().encode()
    status_code, raw, _ = await routes.apply_user(
        "workspace_files", agent, list_body, lambda _state: None
    )
    assert status_code == 200
    listing = cast(dict[str, list[dict[str, object]]], json.loads(raw))
    assert [item["name"] for item in listing["entries"]] == ["STATUS.md", "to_user.md"]

    content_body = (
        HostWorkspaceRead(agent=agent, mode="content", path="STATUS.md").model_dump_json().encode()
    )
    status_code, raw, _ = await routes.apply_user(
        "workspace_files", agent, content_body, lambda _state: None
    )
    assert status_code == 200
    assert cast(dict[str, object], json.loads(raw))["content"] == "ready"


async def test_birth_workers_register_workspace_for_live_document_and_file_reads(
    tmp_path: Path,
) -> None:
    numbering = AgentNumbering("a" * 64, 100, (("mini", 0),))
    request, state, parent = _managed_birth_state(tmp_path, numbering=numbering)
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    roster: dict[UUID, Harness] = {parent.agent: parent.harness}
    births: dict[UUID, ManagedBirthFacts] = {}
    worker_identities: dict[UUID, WorkerIdentity] = {}
    workspaces: dict[UUID, Path] = {parent.agent: parent.workspace}
    active: set[UUID] = set(provisioned.local_agents)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    harness = _RecordingHarness()
    delivery = _IdleDelivery()
    routes = LocalRoutes(
        writes,
        cast(DeliveryService, delivery),
        roster,
        OriginPrincipal("user:fixture"),
        aliases=provisioned.aliases,
        managed_births=births,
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
            outbox=QueueWake(loop),
            delivery=None,
            exchange=unconfigured_exchange,
            harness=cast(RuntimeHarnesses, harness),
            delivery_service=cast(DeliveryService, delivery),
            roster=roster,
            births=births,
            workers=worker_identities,
            workspaces=workspaces,
            bridged=set(),
        )
        service = ManagedBirthService(
            state,
            writes,
            provisioned.aliases,
            lambda: datetime(2026, 12, 21, tzinfo=UTC),
            lambda: _BIRTH_AGENT,
            workers.register,
            stop,
            active=active,
        )
        _ = await service.create_child(
            parent.agent,
            SpawnAgent(model="child-model", label="fresh-child"),
            nullcontext,
        )
        assert _BIRTH_AGENT in active
        assert _BIRTH_AGENT in roster
        assert _BIRTH_AGENT in births
        assert harness.registered == [_BIRTH_AGENT]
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
    numbering = AgentNumbering("a" * 64, 100, (("mini", 0),))
    request, state, parent = _managed_birth_state(
        tmp_path, numbering=numbering, meiva_harness_executable=Path("/usr/bin/false").resolve()
    )
    writes = birth_writer(request, state.config)
    provisioned = provision(writes, state.config, home=request.home, user_home=request.home)
    clock = Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)
    harness = RuntimeHarnesses(
        RuntimeStore(writes, state.config),
        HostHarnessAdapter({}, writes, clock=clock),
        {},
        _no_external_settings,
        lambda settings: HostHarnessAdapter(settings, writes, clock=clock),
        clock,
    )
    launches = _meiva_launches(request, state)
    harness.prepare_meiva_harness = launches.prepare
    roster: dict[UUID, Harness] = {parent.agent: parent.harness}
    births: dict[UUID, ManagedBirthFacts] = {}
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
            outbox=QueueWake(loop),
            delivery=None,
            exchange=unconfigured_exchange,
            harness=harness,
            delivery_service=cast(DeliveryService, delivery),
            roster=roster,
            births=births,
            workers={},
            workspaces={parent.agent: parent.workspace},
            bridged=set(),
        )
        service = ManagedBirthService(
            state,
            writes,
            provisioned.aliases,
            lambda: datetime(2026, 12, 22, tzinfo=UTC),
            lambda: _BIRTH_AGENT,
            workers.register,
            stop,
            active=active,
        )
        entry, alias = await service.create_user_agent(
            harness=Harness.MEIVA,
            model=_MEIVA_MODEL,
            reasoning_effort="high",
            label="  Web Meiva  ",
        )
        assert entry.harness is Harness.MEIVA
        assert entry.meiva_harness == MeivaHarnessProfile(thread_id=alias, delivery="prefix")
        assert entry.birth_label() == "Web Meiva"
        assert _BIRTH_AGENT in active
        assert roster[_BIRTH_AGENT] is Harness.MEIVA
        assert harness.active_harness(_BIRTH_AGENT) is Harness.MEIVA
        assert harness.models[_BIRTH_AGENT] == LiveHostModel(
            model=_MEIVA_MODEL, reasoning_effort="high"
        )
        assert _BIRTH_AGENT not in harness.settings
        launch = launches.configs[_BIRTH_AGENT]
        assert (launch.thread_id, launch.workspace, launch.model) == (
            alias,
            entry.workspace,
            _MEIVA_MODEL,
        )
        assert launch.birth_label == "Web Meiva"
        assert MeivaHarnessSessions(launches.configs.get, writes, clock=clock).configured(
            _BIRTH_AGENT
        )
        stop.set()

    restarted = prepare_managed_birth(
        state.config, registry=state.registry, meiva_home=request.home
    )
    assert restarted is not None
    assert [agent for agent in restarted.config.agents if agent.agent == _BIRTH_AGENT] == [entry]


async def test_sdk_child_birth_on_the_meiva_harness_uses_its_agent_number(
    tmp_path: Path,
) -> None:
    numbering = AgentNumbering("a" * 64, 100, (("mini", 0),))
    request, state, parent = _managed_birth_state(
        tmp_path, numbering=numbering, meiva_harness_executable=Path("/usr/bin/false").resolve()
    )
    birth = _make_birth_service(request, state)

    alias, agent = await birth.create_external_child(
        SpawnAgent(harness=Harness.MEIVA, model=_MEIVA_MODEL, label="sdk-child"),
        spawner=parent.agent,
    )

    (child,) = state.registry.managed_children()
    assert child.agent == agent
    assert child.harness is Harness.MEIVA
    assert child.meiva_harness == MeivaHarnessProfile(thread_id=alias, delivery="prefix")
    assert child.birth_label() == "sdk-child"


async def test_meiva_birth_refuses_an_agent_number_already_used_as_a_thread(
    tmp_path: Path,
) -> None:
    numbering = AgentNumbering("a" * 64, 100, (("mini", 0),))
    request, state, _ = _managed_birth_state(
        tmp_path, numbering=numbering, meiva_harness_executable=Path("/usr/bin/false").resolve()
    )
    workspace = tmp_path / "configured-meiva"
    workspace.mkdir(mode=0o700)
    configured = AgentConfig(
        agent=_RETRY_AGENT,
        workspace=workspace,
        activate=True,
        harness=Harness.MEIVA,
        model=_MEIVA_MODEL,
        meiva_harness=MeivaHarnessProfile(thread_id=101, delivery="prefix"),
        host_node=state.config.node,
    )
    config = HostConfig.model_validate(
        {
            **state.config.model_dump(exclude_unset=True),
            "agents": [*state.config.agents, configured],
        }
    )
    birth = _make_birth_service(request, ManagedBirthState(config, state.profiles, state.registry))

    with pytest.raises(PeerContractError, match="already a Meiva Harness thread"):
        _ = await birth.create_user_agent(
            harness=Harness.MEIVA, model=_MEIVA_MODEL, reasoning_effort="high", label=None
        )
    assert state.registry.managed_children() == ()
    assert not (state.profiles[0].workspace_root / str(_BIRTH_AGENT)).exists()


def test_sdk_spawn_runs_on_the_meiva_harness_only_when_it_names_it(tmp_path: Path) -> None:
    request, state, _ = _managed_birth_state(
        tmp_path,
        numbering=None,
        meiva_harness_executable=Path("/usr/bin/false").resolve(),
    )
    del request
    assert Harness.MEIVA in {profile.harness for profile in state.profiles}
    for model in ("sonnet", "kimi-k3.1-pro"):
        chosen = select_birth_profile(
            state.profiles,
            SpawnAgent(model=model, label="child"),
            default_harness=Harness.MEIVA,
        )
        assert chosen.harness is not Harness.MEIVA
    named = select_birth_profile(
        state.profiles,
        SpawnAgent(harness=Harness.MEIVA, model="kimi-k3.1-pro", label="child"),
        default_harness=Harness.CODEX,
    )
    assert named.harness is Harness.MEIVA
