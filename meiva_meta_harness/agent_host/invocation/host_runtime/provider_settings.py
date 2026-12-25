from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Set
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
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy

from .config import (
    AgentConfig,
    ChatBirthConfig,
    NodeConfig,
    require_executable,
    require_external_directory,
)

CREATION_DISABLED = (
    "Agent creation is not enabled on this host: host.json needs "
    '"enable_sdk": true and the path of at least one harness executable'
)

_log = logging.getLogger(__name__)


def default_provider_home(harness: Harness | str, user_home: Path) -> Path:
    name = harness.value if isinstance(harness, Harness) else harness
    return NodeConfig.default_external_provider_home(name, user_home)


@dataclass(frozen=True, slots=True)
class InputSettings:
    credentials_file: Path | None
    credentials_uid: int
    read_default: Callable[[str, str], object] = agent_default_reader

    def for_agent(self, entry: AgentConfig) -> PromptSettings:
        slices = AgentSlices.resolve(
            {"llm_model": entry.model or entry.harness.value},
            default_reader=self.read_default,
        )
        return PromptSettings(slices, self.credentials_file, self.credentials_uid)


def harness_config(
    config: NodeConfig,
    home: Path,
    entry: AgentConfig,
    environ: Mapping[str, str],
    *,
    user_home: Path,
    meiva_home: Path,
    input_settings: InputSettings,
    balances: LocalSubscriptionBalances | None = None,
    prepare_home: Callable[[Harness, Path], None] | None = None,
) -> HostHarnessConfig:
    executable, provider_home = config.provider_for(entry, user_home=user_home)
    if entry.harness in (Harness.CLAUDE_CODE, Harness.CODEX) and user_home.is_dir():
        provider_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if prepare_home is not None:
        prepare_home(entry.harness, provider_home)
    # Without skip permissions no harness CLI gets a tool call approved, so nothing is mounted.
    deploy = config.deploy if config.harness_skip_permissions else None
    sidecars = None if deploy is None else deploy.sidecars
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
        settings=input_settings.for_agent(entry),
        label=entry.label,
        display_to_user=entry.display_to_user,
        shared_browser=config.harness_skip_permissions and config.has_shared_browser,
        computer_service=sidecars is not None and sidecars.computer_mcp is not None,
        fork_from_session_id=(
            None if entry.fork_origin is None else entry.fork_origin.source_session_id
        ),
        fork_source_workspace=(
            None if entry.fork_origin is None else entry.fork_origin.source_workspace
        ),
    )


def _claude_observer(
    entry: AgentConfig,
    balances: LocalSubscriptionBalances | None,
) -> ClaudeRateLimitObserver | None:
    if balances is None or entry.harness is not Harness.CLAUDE_CODE:
        return None
    return balances.observe_claude


def linked_file_policy(
    config: NodeConfig, home: Path, user_home: Path, config_file: Path, *, darwin: bool
) -> LinkedFilePolicy:
    del config, home, config_file
    return LinkedFilePolicy(user_home.resolve(), darwin=darwin)


def open_workspace_root(root: Path, *, home: Path, workspaces: Iterable[Path]) -> Path:
    """The directory new Agents get their workspaces in, created when it is missing. Raises when no
    Agent can be born there; `workspaces` are those of the Agents the Host has."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    verified_root = require_external_directory(root, home=home)
    if any(verified_root.is_relative_to(workspace.resolve()) for workspace in workspaces):
        raise ValueError("workspace_root overlaps an existing Agent workspace")
    return verified_root


def build_local_birth_profiles(
    config: NodeConfig, *, meiva_home: Path
) -> tuple[ChatBirthConfig, ...]:
    workspace_root = config.workspace_root or workspaces_path(meiva_home)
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
                workspace_root=workspace_root,
                model=None,
                reasoning_effort=None,
            )
        )
    return tuple(profiles)


def select_birth_profile(
    profiles: tuple[ChatBirthConfig, ...], harness: Harness, *, node: str
) -> ChatBirthConfig:
    profile = next((entry for entry in profiles if entry.harness is harness), None)
    if profile is None:
        offered = ", ".join(sorted(entry.harness.value for entry in profiles))
        raise ValueError(
            f"Machine {node} has no {harness.value} harness configured. It has: {offered}."
        )
    return profile


def resolve_target_machine(raw: str | None, *, local_node: str, other_hosts: Set[str]) -> str:
    if raw is None:
        return local_node
    stripped = raw.strip()
    if not stripped:
        raise ValueError("Target machine must not be blank")
    known = (local_node, *sorted(other_hosts - {local_node}))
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


_RESTART_CATALOGUE_TTL = timedelta(minutes=15)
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


class CatalogueUnreadError(ValueError):
    """What a harness offers could not be read now, which says nothing about the model."""


@dataclass(frozen=True, slots=True)
class _Reading:
    option: CreateAgentHarnessOption
    unread: bool = False


type CheckModel = Callable[[Harness, str, str | None], Awaitable[tuple[str, str | None]]]


def _usable_models(option: CreateAgentHarnessOption) -> list[str]:
    return [entry.id for entry in option.models if entry.missing_credential is None]


def _refused(harness: Harness, reason: str, *, unread: bool = False) -> _Reading:
    option = CreateAgentHarnessOption(harness=harness, launchable=False, reason=reason)
    return _Reading(option, unread)


class HarnessRestartCatalogue:
    def __init__(
        self,
        config: NodeConfig,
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
        self._cache: dict[Harness, tuple[datetime, _Reading]] = {}
        self._locks: dict[Harness, asyncio.Lock] = {harness: asyncio.Lock() for harness in Harness}
        self._model_credentials: dict[str, str] = {}

    def _read_meiva_option(self, binary: Path) -> _Reading:
        try:
            catalog = request_harness(
                binary,
                self.meiva_harness_environ,
                ModelsRequest(version=3, type="models", meiva_home=self.meiva_home),
                ModelCatalogView,
                command="--models",
                timeout=_MEIVA_CATALOG_TIMEOUT_S,
            )
        except (OSError, SubprocessError, ValueError) as exc:
            _log.warning("Meiva Harness model catalog could not be read from %s: %s", binary, exc)
            return _refused(Harness.MEIVA, "Model catalog could not be read", unread=True)
        self._model_credentials = catalog.credentials
        models = meiva_model_options(catalog)
        if not models:
            return _refused(Harness.MEIVA, "No models in the model catalog")
        return _Reading(
            CreateAgentHarnessOption(harness=Harness.MEIVA, launchable=True, models=models)
        )

    def _read_option(self, harness: Harness) -> _Reading:
        binary = self.config.executable_for(harness)
        if binary is None:
            return _refused(harness, "Not configured on this host")
        try:
            binary = require_executable(binary)
        except (OSError, ValueError):
            return _refused(harness, "Executable is unavailable")
        if harness is Harness.MEIVA:
            return self._read_meiva_option(binary)
        env = probe_environment(
            harness.value,
            environ=self.environ,
            homes=ProcessHomes(self.user_home, self.host_home, self.meiva_home),
        )
        login = cli_login(harness, str(binary), environment=env, now=self.clock())
        if login.signed_in is False:
            return _refused(harness, login.detail or "Not signed in")
        if login.signed_in is not True:
            return _refused(
                harness, login.detail or "Login status could not be verified", unread=True
            )
        found = probe_cli_models(
            harness,
            str(binary),
            user_home=self.user_home,
            environment=env,
            agy_stdout=login.cli_stdout,
        )
        if found.signed_in is False:
            return _refused(harness, found.error or "Not signed in")
        if not found.models:
            return _refused(harness, found.error or "No models returned by CLI", unread=True)
        return _Reading(
            CreateAgentHarnessOption(
                harness=harness,
                launchable=True,
                models=tuple(_to_model_option(entry) for entry in found.models),
            )
        )

    async def inspect(self, harness: Harness) -> CreateAgentHarnessOption:
        return (await self._reading(harness)).option

    async def _reading(self, harness: Harness) -> _Reading:
        async with self._locks[harness]:
            now = self.clock()
            cached = self._cache.get(harness)
            if cached is None or now - cached[0] >= _RESTART_CATALOGUE_TTL:
                reading = await asyncio.to_thread(self._read_option, harness)
                # Cache only deterministic results; transient timeouts/unread probes must retry.
                if reading.unread:
                    _ = self._cache.pop(harness, None)
                else:
                    self._cache[harness] = (now, reading)
            else:
                _, reading = cached
        return reading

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
        return tuple(await asyncio.gather(*(self._offered(harness) for harness in Harness)))

    async def _offered(self, harness: Harness) -> CreateAgentHarnessOption:
        """What `harness` offers here. A model this host cannot run names the credential it lacks."""
        return (await self._offered_reading(harness)).option

    async def _offered_reading(self, harness: Harness) -> _Reading:
        reading = await self._reading(harness)
        # External CLIs own their login; only the Meiva Harness uses the host's credentials.
        if harness is not Harness.MEIVA or not reading.option.launchable:
            return reading
        return await asyncio.to_thread(self._with_host_credentials, reading)

    def _with_host_credentials(self, reading: _Reading) -> _Reading:
        option = reading.option
        try:
            # Read the file each time: a session does too, and it may have changed since the host
            # started.
            held = read_host_credentials(self.host_home, self.config.credentials_file, uid=self.uid)
        except (OSError, ValueError) as exc:
            _log.warning("Host credentials could not be read: %s", exc)
            return _refused(option.harness, f"Credentials could not be read: {exc}", unread=True)

        def missing(model: str) -> str | None:
            needed = self._model_credentials.get(model)
            return None if needed is None or held.get(needed) is not None else needed

        models = tuple(
            entry.model_copy(update={"missing_credential": missing(entry.id)})
            for entry in option.models
        )
        return _Reading(option.model_copy(update={"models": models}))

    async def check_model(
        self, harness: Harness, model: str, effort: str | None
    ) -> tuple[str, str | None]:
        """The one check of a model and effort an Agent is about to run on, on this host.

        Creation, `configure` and self restart all call it. Returns the catalogue's model id; no
        effort means the model's own default. A refusal names what is available instead;
        `CatalogueUnreadError` when nobody can say."""
        node = self.config.node
        reading = await self._offered_reading(harness)
        option = reading.option
        if not option.launchable:
            reason = option.reason or "Harness is not available on this host"
            refusal = CatalogueUnreadError if reading.unread else ValueError
            raise refusal(f"{harness.value} cannot run on machine {node}: {reason}.")
        canonical = normalize_model_id(model)
        matched = next((entry for entry in option.models if entry.id == canonical), None)
        if matched is None:
            usable = ", ".join(_usable_models(option))
            raise ValueError(
                f"{harness.value} on machine {node} does not offer model {model!r}. "
                + (f"Available: {usable}." if usable else "It has no credential for any model.")
                + await self._other_harness_hint(harness, canonical)
            )
        if matched.missing_credential is not None:
            raise ValueError(
                f"Machine {node} has no {matched.missing_credential}, which model {canonical} "
                "needs. Add it to that machine's credentials file, or choose another model or "
                "machine."
            )
        if effort is not None and effort not in matched.reasoning_effort_options:
            efforts = ", ".join(matched.reasoning_effort_options)
            raise ValueError(
                f"Model {canonical} on {harness.value} does not support reasoning effort "
                f"{effort!r}. " + (f"Available: {efforts}." if efforts else "It takes none.")
            )
        return canonical, effort

    async def _other_harness_hint(self, refused: Harness, model: str) -> str:
        # Only inspect fresh cached catalogues so a rejected model never triggers cold CLI probes.
        now = self.clock()
        offering: list[str] = []
        for harness in Harness:
            if harness is refused:
                continue
            cached = self._cache.get(harness)
            if cached is None or now - cached[0] >= _RESTART_CATALOGUE_TTL:
                continue
            reading = cached[1]
            if harness is Harness.MEIVA and reading.option.launchable:
                reading = await asyncio.to_thread(self._with_host_credentials, reading)
            if model in _usable_models(reading.option):
                offering.append(harness.value)
        if not offering:
            return ""
        return f" {model} runs on {' or '.join(offering)}: name that harness to use it."
