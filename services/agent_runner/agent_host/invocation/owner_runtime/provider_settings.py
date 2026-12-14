import re
import stat
from collections.abc import Callable, Mapping, Set
from datetime import datetime
from functools import partial
from pathlib import Path
from uuid import UUID

from base.agents.inbox.owner_write import OriginPrincipal, machine_schedule_principal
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
    ManagedChatPermit,
    NodeConfig,
    managed_profile_digest,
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
        shared_agy_home = (
            profile.harness is Harness.ANTIGRAVITY and directory == config.antigravity_home
        )
        if info.st_uid != uid or (not shared_agy_home and stat.S_IMODE(info.st_mode) != 0o700):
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


def _is_shared_antigravity_home(config: NodeConfig, profile: ChatBirthConfig) -> bool:
    return (
        profile.harness is Harness.ANTIGRAVITY and profile.provider_home == config.antigravity_home
    )


def validate_birth_isolation(config: NodeConfig, profiles: tuple[ChatBirthConfig, ...]) -> None:
    new_workspaces = {profile.workspace_root for profile in profiles}
    existing_workspaces = {entry.workspace.resolve() for entry in config.agents}
    provider_homes = {profile.provider_home for profile in profiles}
    private_homes = {
        profile.provider_home
        for profile in profiles
        if not _is_shared_antigravity_home(config, profile)
    }
    if _any_overlap(new_workspaces, provider_homes) or _any_overlap(
        existing_workspaces, private_homes
    ):
        raise PeerContractError("Managed child workspaces and provider homes must be separate")
    if _any_overlap(new_workspaces, existing_workspaces):
        raise PeerContractError("Managed birth root overlaps an existing Agent workspace")


def _any_overlap(left: Set[Path], right: Set[Path]) -> bool:
    return any(_overlaps(one, other) for one in left for other in right)


def _overlaps(one: Path, other: Path) -> bool:
    return one.is_relative_to(other) or other.is_relative_to(one)


def select_birth_profile(
    profiles: tuple[ChatBirthConfig, ...], request: SpawnAgent
) -> ChatBirthConfig:
    if not request.model.strip():
        raise ValueError("SDK child birth requires an explicit model")
    candidates = tuple(p for p in profiles if request.harness in (None, p.harness))
    exact = tuple(p for p in candidates if p.model == request.model)
    if exact:
        candidates = exact
    elif request.harness is None:
        candidates = _model_family_profiles(candidates, request.model)
    if len(candidates) != 1:
        if request.harness is None:
            raise ValueError("Cannot infer one enrolled child template; pass an explicit harness")
        raise ValueError("Select a model that identifies one enrolled template for this harness")
    profile = candidates[0]
    _ = ChatBirthConfig.model_validate(
        {
            **profile.model_dump(),
            "model": request.model,
            "reasoning_effort": request.reasoning_effort
            if request.reasoning_effort is not None
            else profile.reasoning_effort,
        }
    )
    return profile


def initial_known_principals(config: NodeConfig, operator: OriginPrincipal) -> set[OriginPrincipal]:
    known = {OriginPrincipal(f"agent:{entry.agent}") for entry in (*config.agents, *config.routes)}
    known.update(
        OriginPrincipal(f"agent:{entry.managed_birth.parent}")
        for entry in config.agents
        if entry.managed_birth is not None and entry.managed_birth.parent is not None
    )
    known.update((operator, OriginPrincipal("system")))
    if config.machine_schedules is not None:
        known.add(machine_schedule_principal(config.node))
    return known


def with_antigravity_birth_profile(
    config: NodeConfig,
    profiles: tuple[tuple[ChatBirthConfig, ManagedChatPermit], ...],
) -> tuple[tuple[ChatBirthConfig, ManagedChatPermit], ...]:
    if (
        not profiles
        or config.antigravity is None
        or config.antigravity_home is None
        or any(profile.harness is Harness.ANTIGRAVITY for profile, _ in profiles)
    ):
        return profiles
    base_profile, base_permit = profiles[0]
    agy_profile = ChatBirthConfig(
        harness=Harness.ANTIGRAVITY,
        executable=config.antigravity,
        provider_home=config.antigravity_home,
        workspace_root=base_profile.workspace_root,
        node_key_file=base_profile.node_key_file,
        model="gemini-4-neon",
        reasoning_effort="medium",
        codex_workspace_tools=False,
        sdk_disable=base_profile.sdk_disable,
    )
    agy_permit = base_permit.model_copy(
        update={"profile_sha256": managed_profile_digest(agy_profile)}
    )
    return (*profiles, (agy_profile, agy_permit))


def resolve_target_machine(raw: str | None, *, local_node: str, peer_nodes: Set[str]) -> str:
    if raw is None:
        return local_node
    stripped = raw.strip()
    if not stripped:
        raise ValueError("Target machine must not be blank")
    known = (local_node, *sorted(peer_nodes - {local_node}))
    if stripped in known:
        return stripped
    dash_target = re.sub(r"[\s_]+", "-", stripped.casefold())
    dash_matches = [
        node for node in known if re.sub(r"[\s_]+", "-", node.casefold()) == dash_target
    ]
    if len(dash_matches) == 1:
        return dash_matches[0]
    compact_target = re.sub(r"[\s_-]+", "", stripped.casefold())
    compact_matches = [
        node for node in known if re.sub(r"[\s_-]+", "", node.casefold()) == compact_target
    ]
    if len(compact_matches) == 1:
        return compact_matches[0]
    raise ValueError(f"Unknown target machine: {raw!r}")


def _model_family_profiles(
    profiles: tuple[ChatBirthConfig, ...], model: str
) -> tuple[ChatBirthConfig, ...]:
    prefix = model.casefold().partition("-")[0]
    enrolled = tuple(
        p
        for p in profiles
        if p.model is not None and p.model.casefold().partition("-")[0] == prefix
    )
    family = {
        "claude": Harness.CLAUDE_CODE,
        "codex": Harness.CODEX,
        "gpt": Harness.CODEX,
        "gemini": Harness.ANTIGRAVITY,
    }.get(prefix)
    return enrolled or tuple(p for p in profiles if p.harness is family)
