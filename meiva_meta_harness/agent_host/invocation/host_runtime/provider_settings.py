from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from subprocess import SubprocessError

from base.agents.model.model_id import normalize_model_id
from base.api_contracts.agent_contract import Harness, ProbedHarnessModel
from base.api_contracts.harness.arp.jsonl import ModelCatalogView, ModelsRequest
from base.api_contracts.host.create_agent import CreateAgentHarnessOption, CreateAgentModelOption
from base.host.env.agent_slices import AgentSlices, agent_default_reader
from base.host.env.processes import ProcessHomes, probe_environment
from base.paths import workspaces_path
from meiva.sdk_surface.harness_cli import request_harness
from meiva.support.credentials import read_host_credentials
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
)
from meiva_meta_harness.agent_host.invocation.provider.prompt_settings import PromptSettings
from meiva_meta_harness.agent_host.invocation.provider.session_config import (
    ClaudeRateLimitObserver,
    HostHarnessConfig,
)
from meiva_meta_harness.domain.birth.harness_cli_login import cli_login
from meiva_meta_harness.domain.birth.harness_model_probe import probe_cli_models
from meiva_meta_harness.domain.birth.model_credential import MissingModelCredentialError
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy

from .config import (
    AgentConfig,
    ChatBirthConfig,
    HostConfig,
    require_executable,
    require_external_directory,
)

CREATION_DISABLED = (
    "Agent creation is not enabled on this host: host.json needs "
    '"enable_sdk": true and the path of at least one harness executable'
)


def default_provider_home(harness: Harness | str, user_home: Path) -> Path:
    name = harness.value if isinstance(harness, Harness) else harness
    return HostConfig.default_external_provider_home(name, user_home)


@dataclass(frozen=True, slots=True)
class InputSettings:
    executable: Path
    environment: Mapping[str, str]
    host_home: Path
    credentials_file: Path | None
    credentials_uid: int | None
    read_default: Callable[[str, str], object] = agent_default_reader

    def for_agent(self, entry: AgentConfig) -> PromptSettings:
        slices = AgentSlices.resolve(
            {"llm_model": entry.model or entry.harness.value},
            default_reader=self.read_default,
        )
        return PromptSettings(
            slices,
            self.executable,
            self.environment,
            self.host_home,
            self.credentials_file,
            self.credentials_uid,
        )


def harness_config(
    config: HostConfig,
    home: Path,
    entry: AgentConfig,
    environ: Mapping[str, str],
    *,
    user_home: Path,
    meiva_home: Path,
    balances: LocalSubscriptionBalances | None = None,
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
        observe_claude_rate_limit=_claude_observer(entry, balances),
        meiva_home=meiva_home,
        input_settings=None if input_settings is None else input_settings.for_agent(entry),
        label=entry.label,
        display_to_user=entry.display_to_user,
    )


def _claude_observer(
    entry: AgentConfig,
    balances: LocalSubscriptionBalances | None,
) -> ClaudeRateLimitObserver | None:
    if balances is None or entry.harness is not Harness.CLAUDE_CODE:
        return None
    return balances.observe_claude


def linked_file_policy(
    config: HostConfig, home: Path, user_home: Path, config_file: Path, *, darwin: bool
) -> LinkedFilePolicy:
    del config, home, config_file
    return LinkedFilePolicy(user_home.resolve(), darwin=darwin)


def build_local_birth_profiles(
    config: HostConfig, *, home: Path, meiva_home: Path
) -> tuple[ChatBirthConfig, ...]:
    workspace_root = config.workspace_root or workspaces_path(meiva_home)
    workspace_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    verified_root = require_external_directory(workspace_root, home=home)
    for entry in config.agents:
        if verified_root.is_relative_to(entry.workspace.resolve()):
            raise ValueError("workspace_root overlaps an existing Agent workspace")
    profiles: list[ChatBirthConfig] = []
    candidates: tuple[tuple[Harness, Path | None], ...] = (
        (Harness.CLAUDE_CODE, config.claude),
        (Harness.CODEX, config.codex),
        (Harness.ANTIGRAVITY, config.antigravity),
        (Harness.MEIVA, config.meiva_harness_executable),
    )
    for harness, executable in candidates:
        if executable is None:
            continue
        profiles.append(
            ChatBirthConfig(
                harness=harness,
                executable=executable,
                workspace_root=verified_root,
                model=None,
                reasoning_effort=None,
            )
        )
    return tuple(profiles)


def _narrow_birth_profiles(
    profiles: tuple[ChatBirthConfig, ...],
    request: SpawnAgent,
    default_harness: Harness | None,
) -> tuple[ChatBirthConfig, ...]:
    # The built-in Meiva harness serves a child only when the spawn names it.
    candidates = tuple(
        p
        for p in profiles
        if request.harness is p.harness
        or (request.harness is None and p.harness is not Harness.MEIVA)
    )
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


def select_user_birth_profile(
    profiles: tuple[ChatBirthConfig, ...],
    *,
    harness: Harness,
    model: str,
    reasoning_effort: str | None,
) -> ChatBirthConfig:
    if not model.strip():
        raise ValueError("Agent creation requires an explicit model")
    candidates = tuple(p for p in profiles if p.harness is harness)
    if not candidates:
        raise ValueError("The requested harness is not configured on this host")
    profile = candidates[0]
    _ = ChatBirthConfig.model_validate(
        {
            **profile.model_dump(),
            "model": model,
            "reasoning_effort": reasoning_effort
            if reasoning_effort is not None
            else profile.reasoning_effort,
        }
    )
    return profile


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


_RESTART_CATALOGUE_TTL = timedelta(minutes=1)
_MEIVA_CATALOG_TIMEOUT_S = 15


def _to_model_option(entry: ProbedHarnessModel) -> CreateAgentModelOption:
    return CreateAgentModelOption(
        id=entry.id,
        reasoning_effort_options=entry.reasoning_effort_options,
        reasoning_effort_default=entry.reasoning_effort_default,
    )


def meiva_model_options(catalog: ModelCatalogView) -> tuple[CreateAgentModelOption, ...]:
    """The Meiva Harness models a new Agent can start on: spawnable and not superseded."""
    return tuple(
        CreateAgentModelOption(
            id=model_id,
            reasoning_effort_options=spec.effort_levels or (),
            reasoning_effort_default=spec.tuning.reasoning_effort if spec.effort_levels else None,
        )
        for model_id, spec in catalog.models.items()
        if spec.spawnable and spec.superseded_by is None
    )


class HarnessRestartCatalogue:
    def __init__(
        self,
        config: HostConfig,
        user_home: Path,
        *,
        host_home: Path,
        meiva_home: Path,
        environ: Mapping[str, str],
        meiva_harness_environ: Mapping[str, str],
        clock: Callable[[], datetime],
        uid: int,
    ) -> None:
        self.uid = uid
        self.config = config
        self.user_home = user_home
        self.host_home = host_home
        self.meiva_home = meiva_home
        self.environ = environ
        self.meiva_harness_environ = meiva_harness_environ
        self.clock = clock
        self._cache: dict[Harness, tuple[datetime, CreateAgentHarnessOption]] = {}
        self._locks: dict[Harness, asyncio.Lock] = {harness: asyncio.Lock() for harness in Harness}
        self._model_credentials: dict[str, str] = {}

    def _read_meiva_option(self, binary: Path) -> CreateAgentHarnessOption:
        try:
            catalog = request_harness(
                binary,
                self.meiva_harness_environ,
                ModelsRequest(version=3, type="models", meiva_home=self.meiva_home),
                ModelCatalogView,
                command="--models",
                timeout=_MEIVA_CATALOG_TIMEOUT_S,
            )
        except (OSError, SubprocessError, ValueError):
            return CreateAgentHarnessOption(
                harness=Harness.MEIVA,
                launchable=False,
                reason="Model catalog could not be read",
            )
        self._model_credentials = catalog.credentials
        models = meiva_model_options(catalog)
        if not models:
            return CreateAgentHarnessOption(
                harness=Harness.MEIVA, launchable=False, reason="No models in the model catalog"
            )
        return CreateAgentHarnessOption(harness=Harness.MEIVA, launchable=True, models=models)

    def _read_option(self, harness: Harness) -> CreateAgentHarnessOption:
        binary = self.config.executable_for(harness)
        if binary is None:
            return CreateAgentHarnessOption(
                harness=harness, launchable=False, reason="Not configured on this host"
            )
        try:
            binary = require_executable(binary)
        except (OSError, ValueError):
            return CreateAgentHarnessOption(
                harness=harness, launchable=False, reason="Executable is unavailable"
            )
        if harness is Harness.MEIVA:
            return self._read_meiva_option(binary)
        env = probe_environment(
            harness.value,
            environ=self.environ,
            homes=ProcessHomes(self.user_home, self.host_home, self.meiva_home),
        )
        login = cli_login(harness, str(binary), environment=env, now=self.clock())
        if login.signed_in is False:
            return CreateAgentHarnessOption(
                harness=harness,
                launchable=False,
                reason=login.detail or "Not signed in",
            )
        if login.signed_in is not True:
            return CreateAgentHarnessOption(
                harness=harness,
                launchable=False,
                reason=login.detail or "Login status could not be verified",
            )
        found = probe_cli_models(
            harness,
            str(binary),
            user_home=self.user_home,
            environment=env,
            agy_stdout=login.cli_stdout,
        )
        if found.signed_in is False:
            return CreateAgentHarnessOption(
                harness=harness,
                launchable=False,
                reason=found.error or "Not signed in",
            )
        if not found.models:
            return CreateAgentHarnessOption(
                harness=harness,
                launchable=False,
                reason=found.error or "No models returned by CLI",
            )
        return CreateAgentHarnessOption(
            harness=harness,
            launchable=True,
            models=tuple(_to_model_option(entry) for entry in found.models),
        )

    async def inspect(self, harness: Harness) -> CreateAgentHarnessOption:
        async with self._locks[harness]:
            now = self.clock()
            cached = self._cache.get(harness)
            if cached is None or now - cached[0] >= _RESTART_CATALOGUE_TTL:
                option = await asyncio.to_thread(self._read_option, harness)
                self._cache[harness] = (now, option)
            else:
                _, option = cached
        return option

    async def inspect_all(self, *, birth_enabled: bool) -> tuple[CreateAgentHarnessOption, ...]:
        if not birth_enabled:
            return tuple(
                CreateAgentHarnessOption(
                    harness=harness,
                    launchable=False,
                    reason=CREATION_DISABLED,
                )
                for harness in Harness
            )
        return tuple(await asyncio.gather(*(self.inspect(harness) for harness in Harness)))

    async def validate_creation(
        self, harness: Harness, model: str, effort: str | None
    ) -> tuple[str, str | None]:
        canonical = normalize_model_id(model)
        if not canonical:
            raise ValueError("Selected model must not be blank")
        option = await self.inspect(harness)
        if not option.launchable:
            raise ValueError(option.reason or "Harness is not available on this host")
        matched = next((entry for entry in option.models if entry.id == canonical), None)
        if matched is None:
            raise ValueError("Selected model is not available for this harness on this host")
        if matched.reasoning_effort_options:
            if effort is None:
                raise ValueError("Selected model requires a reasoning effort")
            if effort not in matched.reasoning_effort_options:
                raise ValueError("Selected reasoning effort is not supported for this model")
        elif effort is not None:
            raise ValueError("Selected model does not accept a reasoning effort")
        return canonical, effort

    async def require_model_credential(self, harness: Harness, model: str) -> None:
        """Refuse a Meiva Harness model whose provider credential this host does not hold.

        External CLIs own their login. A model outside the catalog is not this check's question."""
        if harness is not Harness.MEIVA:
            return
        _ = await self.inspect(harness)
        credential = self._model_credentials.get(model)
        if credential is None:
            return
        # Read the file now: a session does too, and it may have changed since the host started.
        held = await asyncio.to_thread(
            read_host_credentials, self.host_home, self.config.credentials_file, uid=self.uid
        )
        if held.get(credential) is None:
            raise MissingModelCredentialError(credential, model=model, node=self.config.node)

    async def supports(self, harness: Harness, model: str, effort: str | None) -> bool:
        option = await self.inspect(harness)
        return any(
            entry.id == model and (effort is None or effort in entry.reasoning_effort_options)
            for entry in option.models
        )
