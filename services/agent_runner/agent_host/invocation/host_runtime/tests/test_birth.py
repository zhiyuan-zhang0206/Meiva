from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.host.atomic_io import write_text_atomic
from services.agent_runner.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    configure_birth,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    MeivaHarnessProfile,
    RouteConfig,
    read_config,
)
from services.agent_runner.agent_host.invocation.host_runtime.provider_settings import (
    build_local_birth_profiles,
    harness_config,
    linked_file_policy,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import (
    provision,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    route_row,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry_store import (
    RegistryConflictError,
    upsert_rows,
)
from services.agent_runner.agent_host.lifecycle.instance import (
    AlreadyRunningError,
    HeldInstanceLock,
)

from .birth_fixture import birth_fixture, birth_writer, fixture_registry

_BIRTH_AGENT = UUID("0190a000-0000-7000-8000-000000000003")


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
    assert config.peer is None and config.workspace_root is None
    workspace = account / ".meiva" / "workspaces" / "405"
    report = workspace / "reports" / "summary.md"
    report.parent.mkdir(parents=True)
    _ = report.write_text("Local fixture")

    policy = linked_file_policy(config, request.home, account, request.config, darwin=False)
    assert policy.target(workspace, "./reports/summary.md", legacy_alias=405) == report
    for private in (
        config.local_token_file,
        request.config,
        request.home / ".claude" / "settings.txt",
        account / ".gemini" / "antigravity-cli" / "account.txt",
        request.home / "state" / "runtime.txt",
    ):
        with pytest.raises(ValueError, match="unavailable"):
            _ = policy.target(workspace, private.as_uri(), legacy_alias=405)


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
        clock=system_clock().now,
    )
    assert options.harness_skip_permissions is node_opt_in


def test_managed_codex_workspace_is_an_explicit_active_profile(tmp_path: Path) -> None:
    request, agent = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    assert agent.codex_workspace_tools is False
    codex = {
        **agent.model_dump(mode="python"),
        "harness": Harness.CODEX,
        "codex_workspace_tools": True,
    }
    node_fields = {
        **node.model_dump(mode="python"),
        "codex": Path("/usr/bin/false"),
        "agents": [codex],
    }
    with pytest.raises(ValueError, match="require the host SDK"):
        _ = HostConfig.model_validate(node_fields)
    managed = HostConfig.model_validate({**node_fields, "enable_sdk": True})
    assert managed.agents[0].codex_workspace_tools is True
    for changes in (
        {"activate": False},
        {"harness": Harness.CLAUDE_CODE},
    ):
        with pytest.raises(ValueError, match="active Codex"):
            _ = AgentConfig.model_validate({**codex, **changes})


def test_claude_balance_source_requires_the_configured_local_agent(tmp_path: Path) -> None:
    request, agent = birth_fixture(tmp_path)
    node = read_config(request.config, home=request.home)
    config = {
        **node.model_dump(mode="python"),
        "subscription_balances": ({"provider": "claude", "account": "fixture"},),
        "claude_balance_source": {"agent": agent.agent, "account": "fixture"},
    }
    assert HostConfig.model_validate(config).claude_balance_source is not None
    with pytest.raises(ValueError, match="active local Claude Code Agent"):
        _ = HostConfig.model_validate(
            {**config, "claude_balance_source": {"agent": _BIRTH_AGENT, "account": "fixture"}}
        )
    with pytest.raises(ValueError, match="configured subscription account"):
        _ = HostConfig.model_validate({**config, "subscription_balances": ()})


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
                user_home=tmp_path,
            )
        assert not (request.home / "state" / "managed-chat-births.json").exists()
        return

    state = prepare_managed_birth(
        configured, registry=fixture_registry(request.home), user_home=tmp_path
    )
    assert state is not None
    expected_profiles = build_local_birth_profiles(
        configured, home=request.home, user_home=tmp_path
    )
    assert state.profiles == expected_profiles
    assert tuple(profile.harness for profile in state.profiles) == (
        Harness.CLAUDE_CODE,
        Harness.CODEX,
        Harness.ANTIGRAVITY,
    )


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
) -> set[Path]:
    """Make the first birth fail on a conflicting route, then clear it; return the prepared workspaces."""
    blocker = route_row(RouteConfig(agent=_BIRTH_AGENT, host_node="air"))
    with registry.write() as conn:
        _ = upsert_rows(conn, (blocker,), recorded_at="2026-12-17T00:00:00+00:00")
    with pytest.raises(RegistryConflictError, match="registered as a remote route"):
        _ = configure_birth(request, allocate_agent=allocate, registry=registry)
    assert read_config(request.config, home=request.home).agents == [old_agent]
    prepared = set(request.workspace_root.iterdir()) - {old_agent.workspace}
    assert len(prepared) == 1
    with registry.write() as conn:
        _ = conn.execute("DELETE FROM host_agent_registry WHERE agent_uuid = ?", (blocker.agent,))
    return prepared


def test_birth_reuses_reserved_identity_and_workspace_after_failed_registry_write(
    tmp_path: Path,
) -> None:
    request, old_agent = birth_fixture(tmp_path)
    allocated: list[UUID] = []

    def allocate() -> UUID:
        allocated.append(_BIRTH_AGENT)
        return _BIRTH_AGENT

    registry = fixture_registry(request.home)
    config_before = request.config.read_bytes()
    prepared = _fail_birth_once_on_a_remote_route(request, old_agent, registry, allocate)
    result = configure_birth(request, allocate_agent=allocate, registry=registry)
    assert result.workspace in prepared
    assert result.workspace != old_agent.workspace
    assert result.route.agent == _BIRTH_AGENT
    assert allocated == [_BIRTH_AGENT]

    config = read_config(request.config, home=request.home)
    assert config.agents[0] == old_agent
    assert len(config.agents) == 2
    assert config.routes == []
    assert configure_birth(request, allocate_agent=allocate, registry=registry) == result
    assert allocated == [_BIRTH_AGENT]
    assert set(request.workspace_root.iterdir()) == {*prepared, old_agent.workspace}
    assert request.config.read_bytes() == config_before
    assert not (request.home / "state" / "births").exists()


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


def test_birth_rejects_replaced_workspace(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    result = configure_birth(
        request, allocate_agent=lambda: _BIRTH_AGENT, registry=fixture_registry(request.home)
    )
    _ = result.workspace.rename(request.workspace_root / "displaced")
    result.workspace.mkdir()
    config_before = request.config.read_bytes()
    with pytest.raises(ValueError, match="workspace was replaced"):
        _ = configure_birth(
            request, allocate_agent=lambda: _BIRTH_AGENT, registry=fixture_registry(request.home)
        )
    assert request.config.read_bytes() == config_before


def test_birth_does_not_reuse_key_for_different_config(tmp_path: Path) -> None:
    request, _ = birth_fixture(tmp_path)
    _ = configure_birth(
        request, allocate_agent=lambda: _BIRTH_AGENT, registry=fixture_registry(request.home)
    )
    with pytest.raises(ValueError, match="operation key already identifies a different creation"):
        _ = configure_birth(
            replace(request, model="different"),
            allocate_agent=lambda: _BIRTH_AGENT,
            registry=fixture_registry(request.home),
        )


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


@pytest.mark.parametrize("field", ["initial_session_id", "forward_resume_registry"])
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
