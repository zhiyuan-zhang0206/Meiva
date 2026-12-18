from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Literal

from base.agents.birth.harness_cli_login import cli_environment, cli_login
from base.agents.birth.harness_model_probe import probe_cli_models
from base.agents.inbox.host_write import OriginPrincipal, machine_schedule_principal
from base.agents.incarnation.host_sdk import SpawnAgent
from base.agents.to_user.host_links import LinkedFilePolicy
from base.api_contracts.agent_contract import Harness, ProbedHarnessModel
from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.providers.registry import build_model_catalog
from meiva.input_composer.startup import ComposerSettings
from services.agent_runner.agent_host.invocation.external.host_commands import launch_field_reader
from services.agent_runner.agent_host.invocation.host_turn_types import ExternalHarnessHandoff
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    ClaudeRateLimitObserver,
    HostHarnessConfig,
)

from .config import (
    AgentConfig,
    ChatBirthConfig,
    NodeConfig,
    require_executable,
    require_external_directory,
)
from .peer.subscription_balances import LocalSubscriptionBalances


def default_provider_home(harness: Harness | str, user_home: Path) -> Path:
    name = harness.value if isinstance(harness, Harness) else harness
    return NodeConfig.default_external_provider_home(name, user_home)


@dataclass(frozen=True, slots=True)
class InputSettings:
    catalog: ModelCatalog
    keys: ProviderKeys
    read_default: Callable[[str, str], object]

    @classmethod
    def load(cls, home: Path, environ: Mapping[str, str]) -> InputSettings:
        catalog = build_model_catalog(home=home)
        keys = ProviderKeys.read(catalog.key_envs, environ=environ, env_file={})
        return cls(catalog, keys, launch_field_reader(environ))

    def for_agent(self, entry: AgentConfig) -> ComposerSettings:
        slices = AgentSlices.resolve(
            {"llm_model": entry.model or entry.harness.value},
            default_reader=self.read_default,
        )
        return ComposerSettings(slices, self.catalog, self.keys)


def harness_config(
    config: NodeConfig,
    home: Path,
    entry: AgentConfig,
    environ: Mapping[str, str],
    *,
    user_home: Path,
    clock: Callable[[], datetime],
    managed_claude_credentials: bool = False,
    on_persist_balance: Callable[[SubscriptionBalance], None] | None = None,
    prepare_home: Callable[[Harness, Path], None] | None = None,
    input_settings: InputSettings | None = None,
) -> HostHarnessConfig:
    executable, provider_home = config.provider_for(entry, user_home=user_home)
    if entry.harness in (Harness.CLAUDE_CODE, Harness.CODEX) and user_home.is_dir():
        provider_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if prepare_home is not None:
        prepare_home(entry.harness, provider_home)
    return HostHarnessConfig(
        harness=entry.harness,
        workspace=require_external_directory(entry.workspace, home=home),
        environ=environ,
        executable=require_executable(executable),
        provider_home=require_external_directory(
            provider_home, home=home, allow_parent_of_home=True
        ),
        model=entry.model,
        reasoning_effort=entry.reasoning_effort,
        harness_skip_permissions=config.harness_skip_permissions,
        external_handoff=resolved_external_handoff(config, home, entry, user_home=user_home),
        codex_workspace_tools=entry.codex_workspace_tools,
        managed_claude_credentials=managed_claude_credentials
        and entry.harness is Harness.CLAUDE_CODE,
        observe_claude_rate_limit=_claude_observer(
            config, home, entry, clock, on_persist=on_persist_balance
        ),
        meiva_home=home,
        input_settings=None if input_settings is None else input_settings.for_agent(entry),
        label=entry.birth_label(),
        display_to_user=entry.birth_display_to_user(),
    )


def resolved_external_handoff(
    config: NodeConfig, home: Path, entry: AgentConfig, *, user_home: Path
) -> ExternalHarnessHandoff | None:
    del config
    handoff = entry.external_handoff
    if handoff is None:
        return None
    provider = handoff.from_provider_home or default_provider_home(handoff.from_harness, user_home)
    return handoff.model_copy(
        update={
            "from_provider_home": require_external_directory(
                provider, home=home, allow_parent_of_home=True
            )
        }
    )


def _claude_observer(
    config: NodeConfig,
    home: Path,
    entry: AgentConfig,
    clock: Callable[[], datetime],
    *,
    on_persist: Callable[[SubscriptionBalance], None] | None = None,
) -> ClaudeRateLimitObserver | None:
    if entry.harness is not Harness.CLAUDE_CODE:
        return None
    claude_accounts = [a for a in config.subscription_balances if a.provider == "claude"]
    source = config.claude_balance_source
    account: SubscriptionAccount | None = None
    if source is not None:
        if source.agent == entry.agent:
            account = SubscriptionAccount(provider="claude", account=source.account)
    elif len(claude_accounts) == 1:
        account = claude_accounts[0]
    elif not claude_accounts:
        account = SubscriptionAccount(provider="claude", account="claude")
    if account is None:
        return None
    balances = LocalSubscriptionBalances(
        home,
        config.node,
        home.stat().st_uid,
        config.subscription_balances,
        clock,
        claude=config.claude,
        on_persist=on_persist,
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
    provider_roots: list[Path | None] = []
    if config.peer is not None:
        protected.append(config.peer.node_key_file)
    if config.node_key_file is not None:
        protected.append(config.node_key_file)
    for entry in config.agents:
        if entry.external_handoff is not None:
            provider_roots.append(entry.external_handoff.from_provider_home)
        for profile in (entry.native, entry.native_fallback):
            if profile is not None:
                protected.append(profile.key_file)
    account_home = user_home.resolve()
    shared_homes = (account_home, home.resolve(), account_home / ".codex", account_home / ".claude")
    private_provider_roots = tuple(
        resolved
        for root in provider_roots
        if root is not None and (resolved := root.resolve()) not in shared_homes
    )
    private_paths = tuple(path.resolve() for path in protected if path is not None)
    return LinkedFilePolicy(account_home, (*private_paths, *private_provider_roots), darwin)


def build_local_birth_profiles(
    config: NodeConfig, *, home: Path, user_home: Path
) -> tuple[ChatBirthConfig, ...]:
    key_file = config.effective_node_key_file()
    if key_file is None:
        return ()
    workspace_root = config.workspace_root or (user_home / ".meiva" / "workspaces")
    workspace_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    verified_root = require_external_directory(workspace_root, home=home)
    for entry in config.agents:
        if verified_root.is_relative_to(entry.workspace.resolve()):
            raise ValueError("workspace_root overlaps an existing Agent workspace")
    profiles: list[ChatBirthConfig] = []
    candidates: tuple[
        tuple[Literal[Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY], Path | None], ...
    ] = (
        (Harness.CLAUDE_CODE, config.claude),
        (Harness.CODEX, config.codex),
        (Harness.ANTIGRAVITY, config.antigravity),
    )
    for harness, executable in candidates:
        if executable is None:
            continue
        profiles.append(
            ChatBirthConfig(
                harness=harness,
                executable=executable,
                workspace_root=verified_root,
                node_key_file=key_file,
                model=None,
                reasoning_effort=None,
                codex_workspace_tools=(harness is Harness.CODEX),
            )
        )
    return tuple(profiles)


def _narrow_birth_profiles(
    profiles: tuple[ChatBirthConfig, ...],
    request: SpawnAgent,
    default_harness: Harness | None,
) -> tuple[ChatBirthConfig, ...]:
    candidates = tuple(p for p in profiles if request.harness in (None, p.harness))
    exact = tuple(p for p in candidates if p.model == request.model)
    if exact:
        return exact
    if request.harness is not None:
        return candidates
    narrowed = _model_family_profiles(candidates, request.model)
    if len(narrowed) > 1 and default_harness is not None:
        preferred = tuple(p for p in narrowed if p.harness is default_harness)
        if preferred:
            return preferred
    return narrowed


def select_birth_profile(
    profiles: tuple[ChatBirthConfig, ...],
    request: SpawnAgent,
    *,
    default_harness: Harness | None = None,
) -> ChatBirthConfig:
    if not request.model.strip():
        raise ValueError("SDK child birth requires an explicit model")
    candidates = _narrow_birth_profiles(profiles, request, default_harness)
    if not candidates:
        raise ValueError("The requested child harness is not configured on this node")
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
    """The fixed non-Agent principals this node admits; every Agent principal is admitted."""
    return {operator, OriginPrincipal("system"), machine_schedule_principal(config.node)}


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
        "o1": Harness.CODEX,
        "o3": Harness.CODEX,
        "o4": Harness.CODEX,
        "gemini": Harness.ANTIGRAVITY,
    }.get(prefix)
    matched = enrolled or tuple(p for p in profiles if p.harness is family)
    return matched if (matched or family is not None) else profiles


_FALLBACK_CATALOGUE_TTL = timedelta(minutes=1)


class FallbackCatalogue:
    def __init__(
        self,
        config: NodeConfig,
        user_home: Path,
        environ: Mapping[str, str],
        clock: Callable[[], datetime],
    ) -> None:
        self.config, self.user_home, self.environ, self.clock = config, user_home, environ, clock
        self._cache: dict[Harness, tuple[datetime, tuple[ProbedHarnessModel, ...]]] = {}
        self._lock = asyncio.Lock()

    def _read(self, harness: Harness) -> tuple[ProbedHarnessModel, ...]:
        binary = self.config.executable_for(harness)
        if binary is None:
            return ()
        try:
            binary = require_executable(binary)
            home = self.config.default_external_provider_home(harness.value, self.user_home)
        except (OSError, ValueError):
            return ()
        env = cli_environment(harness, self.environ, home=home, path_env=self.environ.get("PATH"))
        login = cli_login(harness, str(binary), environment=env, now=self.clock())
        if login.signed_in is not True:
            return ()
        found = probe_cli_models(
            harness, str(binary), home=home, environment=env, agy_stdout=login.cli_stdout
        )
        return () if found.signed_in is False else found.models

    async def supports(self, harness: Harness, model: str, effort: str | None) -> bool:
        async with self._lock:
            now = self.clock()
            cached = self._cache.get(harness)
            if cached is None or now - cached[0] >= _FALLBACK_CATALOGUE_TTL:
                models = await asyncio.to_thread(self._read, harness)
                self._cache[harness] = (now, models)
            else:
                _, models = cached
        return any(
            entry.id == model and (effort is None or effort in entry.reasoning_effort_options)
            for entry in models
        )
