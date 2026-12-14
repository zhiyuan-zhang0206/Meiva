import stat
from collections.abc import Callable, Mapping, Set
from datetime import datetime
from functools import partial
from pathlib import Path
from uuid import UUID

from base.agents.incarnation.owner_sdk import SpawnAgent
from base.agents.to_user.owner_links import LinkedFilePolicy
from base.api_contracts.agent_contract import Harness
from base.api_contracts.status import SubscriptionAccount
from base.cluster.authority.peer_contract.trust import PeerContractError
from services.agent_runner.agent_host.invocation.owner_turn_types import ExternalHarnessHandoff
from services.agent_runner.agent_host.invocation.provider.agy_mcp_workspace import (
    PinnedWorkspaceRead,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import (
    ClaudeRateLimitObserver,
    OwnerHarnessConfig,
)

from .config import (
    AgentConfig,
    ChatBirthConfig,
    NodeConfig,
    require_executable,
    require_external_directory,
)
from .peer.operator_wire import LiveOwnerModel
from .peer.subscription_balances import LocalSubscriptionBalances


def harness_config(
    config: NodeConfig,
    home: Path,
    entry: AgentConfig,
    environ: Mapping[str, str],
    *,
    clock: Callable[[], datetime],
    managed_claude_credentials: bool = False,
) -> OwnerHarnessConfig:
    executable, provider_home = config.provider_for(entry)
    return OwnerHarnessConfig(
        harness=entry.harness,
        workspace=require_external_directory(entry.workspace, home=home),
        environ=environ,
        executable=require_executable(executable),
        provider_home=require_external_directory(provider_home, home=home),
        model=entry.model,
        reasoning_effort=entry.reasoning_effort,
        sdk_disable=entry.sdk_disable,
        user_delivery_mode="prefix" if entry.user_delivery_mode == "prefix" else "naive",
        harness_skip_permissions=config.harness_skip_permissions or entry.harness_skip_permissions,
        external_handoff=resolved_external_handoff(config, home, entry),
        codex_workspace_tools=entry.codex_workspace_tools,
        managed_claude_credentials=managed_claude_credentials
        and entry.harness is Harness.CLAUDE_CODE,
        antigravity_workspace_reads={
            name: PinnedWorkspaceRead(read.path, bytes.fromhex(read.sha256))
            for name, read in entry.antigravity_workspace_reads.items()
        },
        observe_claude_rate_limit=_claude_observer(config, home, entry, clock)
        if managed_claude_credentials
        else None,
    )


def resolved_external_handoff(
    config: NodeConfig, home: Path, entry: AgentConfig
) -> ExternalHarnessHandoff | None:
    handoff = entry.external_handoff
    if handoff is None:
        return None
    provider = handoff.from_provider_home or config.default_external_provider_home(
        handoff.from_harness
    )
    if provider is None:
        raise ValueError("The external handoff has no approved source provider home")
    return handoff.model_copy(
        update={"from_provider_home": require_external_directory(provider, home=home)}
    )


def harness_configs_for(
    config: NodeConfig,
    home: Path,
    environ: Mapping[str, str],
    local: Set[UUID],
    *,
    clock: Callable[[], datetime],
    managed_claude_credentials: bool,
) -> dict[UUID, OwnerHarnessConfig]:
    return {
        entry.agent: harness_config(
            config,
            home,
            entry,
            environ,
            clock=clock,
            managed_claude_credentials=managed_claude_credentials,
        )
        for entry in config.agents
        if entry.agent in local and entry.native is None
    }


def live_handoff_models(profiles: Mapping[UUID, OwnerHarnessConfig]) -> dict[UUID, LiveOwnerModel]:
    return {
        agent: LiveOwnerModel(model=profile.model, reasoning_effort=profile.reasoning_effort)
        for agent, profile in profiles.items()
        if profile.external_handoff is not None and profile.model is not None
    }


def _claude_observer(
    config: NodeConfig, home: Path, entry: AgentConfig, clock: Callable[[], datetime]
) -> ClaudeRateLimitObserver | None:
    source = config.claude_balance_source
    if source is None or source.agent != entry.agent or entry.harness is not Harness.CLAUDE_CODE:
        return None
    account = SubscriptionAccount(provider="claude", account=source.account)
    balances = LocalSubscriptionBalances(
        home, config.node, home.stat().st_uid, config.subscription_balances, clock
    )
    return partial(balances.observe_claude, account)


def linked_file_policy(
    config: NodeConfig, home: Path, user_home: Path, config_file: Path, *, darwin: bool
) -> LinkedFilePolicy:
    protected: list[Path | None] = [
        home / "run",
        home / "state",
        home / "db-authority",
        home / "secrets",
        config_file,
        config.local_token_file,
    ]
    provider_roots = [
        config.claude_config_dir,
        config.codex_home,
        config.antigravity_home,
    ]
    if config.peer is not None:
        protected.append(config.peer.node_key_file)
    if schedules := config.machine_schedules:
        protected.extend((schedules.node_key_file, *schedules.secret_env_files.values()))
    for entry in config.agents:
        provider_roots.extend((entry.provider_home, entry.claude_config_dir))
        if entry.external_handoff is not None:
            provider_roots.append(entry.external_handoff.from_provider_home)
        if entry.native is not None:
            protected.append(entry.native.key_file)
    provider_roots.extend(scope.profile.provider_home for scope in config.birth_scopes())
    account_home = user_home.resolve()
    shared_homes = (account_home, home.resolve(), account_home / ".codex")
    private_provider_roots = tuple(
        resolved
        for root in provider_roots
        if root is not None and (resolved := root.resolve()) not in shared_homes
    )
    private_paths = tuple(path.resolve() for path in protected if path is not None)
    return LinkedFilePolicy(account_home, (*private_paths, *private_provider_roots), darwin)


def validate_birth_workspace(
    config: NodeConfig, profile: ChatBirthConfig, home: Path, uid: int
) -> None:
    for directory in (profile.workspace_root, profile.provider_home):
        if require_external_directory(directory, home=home) != directory:
            raise PeerContractError("Managed birth directories must be canonical")
        info = directory.stat()
        if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
            raise PeerContractError("Managed birth directories must be service-owned and private")
    if (
        require_executable(profile.executable) != profile.executable
        or profile.provider_home.is_relative_to(profile.workspace_root)
        or profile.workspace_root.is_relative_to(profile.provider_home)
    ):
        raise PeerContractError("Managed birth executable and workspace profile are inconsistent")

    executable = {
        Harness.CLAUDE_CODE: config.claude,
        Harness.CODEX: config.codex,
        Harness.ANTIGRAVITY: config.antigravity,
    }[profile.harness]
    if executable != profile.executable:
        raise PeerContractError("Managed birth executable differs from the normal provider")


def validate_birth_isolation(config: NodeConfig, profiles: tuple[ChatBirthConfig, ...]) -> None:
    new_workspaces = {profile.workspace_root for profile in profiles}
    existing_workspaces = {entry.workspace.resolve() for entry in config.agents}
    provider_homes = {profile.provider_home for profile in profiles}
    for workspace in new_workspaces | existing_workspaces:
        if any(_overlaps(workspace, home) for home in provider_homes):
            raise PeerContractError("Managed child workspaces and provider homes must be separate")
    for workspace in new_workspaces:
        if any(_overlaps(workspace, existing) for existing in existing_workspaces):
            raise PeerContractError("Managed birth root overlaps an existing Agent workspace")


def _overlaps(one: Path, other: Path) -> bool:
    return one.is_relative_to(other) or other.is_relative_to(one)


def select_birth_profile(
    profiles: tuple[ChatBirthConfig, ...],
    request: SpawnAgent,
    preferred_harness: Harness | None,
    *,
    default_profile: ChatBirthConfig | None = None,
) -> ChatBirthConfig:
    candidates = [
        profile
        for profile in profiles
        if request.harness in (None, profile.harness)
        and request.model in (None, profile.model)
        and request.reasoning_effort in (None, profile.reasoning_effort)
    ]
    if request.harness is None:
        preferred = [profile for profile in candidates if profile.harness is preferred_harness]
        if preferred:
            candidates = preferred
        elif (
            len(candidates) > 1
            and (request.model, request.reasoning_effort) == (None, None)
            and default_profile is not None
            and default_profile in candidates
        ):
            return default_profile
    if len(candidates) != 1:
        raise ValueError("Select one authorized local child profile by harness, model, or effort")
    return candidates[0]
