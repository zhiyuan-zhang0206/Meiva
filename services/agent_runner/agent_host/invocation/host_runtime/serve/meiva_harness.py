"""Build the host-side launch configuration for each Meiva Harness Agent."""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import fields
from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from base.config.environment_read import environment_field_reader
from base.host.env.agent_env import ModelOverrides
from base.host.env.agent_slices import (
    AgentKernel,
    AgentSlices,
    HistoryDump,
    LlmCallPolicy,
    MemoryRecall,
    Prompt,
    Sandbox,
    SkillRecall,
)
from base.host.env.config_lite_table import FIELD_DOMAINS, SENSITIVE_FIELDS
from base.host.env.dotenv_boot import load_meiva_env
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.providers.registry import build_model_catalog
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.meiva_harness.record import HARNESS_DB_FILENAME

from ..config import AgentConfig, read_native_model_key, require_external_directory

_UNAVAILABLE_SDK = ("files", "mcps", "schedules", "understand")
_LEGACY_SDK = (
    "agents.spawn",
    "agents.spawn_impl",
    "self.attach",
    "self.compact",
)
_SLICE_TYPES = (
    Prompt,
    MemoryRecall,
    SkillRecall,
    HistoryDump,
    LlmCallPolicy,
    ModelOverrides,
    Sandbox,
    AgentKernel,
)


def _model_key_alias(model: str, catalog: ModelCatalog) -> str | None:
    if model not in catalog.models:
        return None
    return next(
        (
            binding.key_env
            for prefix, binding in catalog.bindings.items()
            if model.startswith(prefix)
        ),
        None,
    )


class _HostConfig(Protocol):
    @property
    def agents(self) -> Sequence[AgentConfig]: ...

    @property
    def node(self) -> str: ...

    @property
    def enable_sdk(self) -> bool: ...


def managed_model_keys(config: _HostConfig, *, home: Path) -> dict[str, str | None]:
    catalog = build_model_catalog(home=home)
    models = {
        entry.model
        for entry in config.agents
        if entry.activate
        and entry.model is not None
        and entry.native is not None
        and entry.native.model_credentials_from_runner
    }
    return {model: _model_key_alias(model, catalog) for model in sorted(models)}


def native_child_environment(
    environ: Mapping[str, str], *, node: str, timezone: str
) -> dict[str, str]:
    return {**environ, "MEIVA_MACHINE_NAME": node, "TZ": timezone}


_SETTINGS = TypeAdapter(dict[str, JsonValue])


def _resolved_settings(slices: AgentSlices) -> dict[str, JsonValue]:
    names = set(FIELD_DOMAINS) | set(slices.pins)
    for slice_type in _SLICE_TYPES:
        names.update(field.name for field in fields(slice_type))
    raw = {
        name: slices.read(FIELD_DOMAINS.get(name, "agent"), name)
        for name in sorted(names)
        if name not in SENSITIVE_FIELDS
    }
    return _SETTINGS.validate_json(json.dumps(raw, default=str, allow_nan=False))


def _entry_slices(
    entry: AgentConfig,
    *,
    model: str,
    profiles: dict[tuple[str, str | None], AgentSlices],
    disabled_sdk: tuple[str, ...],
    read_default: Callable[[str, str], object],
) -> AgentSlices:
    scope = (model, entry.reasoning_effort)
    if scope not in profiles:
        profiles[scope] = AgentSlices.resolve(
            {
                "llm_model": model,
                "sdk_disable": disabled_sdk,
                "reasoning_effort": entry.reasoning_effort or "",
            },
            default_reader=read_default,
        )
    return profiles[scope]


def _model_source(
    entry: AgentConfig,
    *,
    model: str,
    catalog: ModelCatalog,
    home: Path,
    runner_provider_environment: Mapping[str, str],
) -> tuple[Path | None, str | None, str | None]:
    alias = _model_key_alias(model, catalog)
    if alias is None:
        return None, None, f"native model {model} is not in the configured catalog"
    native = entry.native
    if native is None:
        raise ValueError("Meiva harness requires its explicit native profile")
    if native.key_file is not None:
        try:
            _ = read_native_model_key(native.key_file, home=home)
        except (OSError, ValueError) as error:
            return (
                None,
                None,
                f"native model profile {model} is unavailable ({type(error).__name__})",
            )
        return native.key_file.resolve(strict=True), None, None
    keys = ProviderKeys.read((alias,), environ=runner_provider_environment, env_file={})
    if not keys.present(alias):
        return None, None, f"missing model credential {alias} for {model}"
    return None, keys.get(alias), None


def resolve_harness_environment(
    environ: Mapping[str, str], *, node: str, timezone: str, home: Path
) -> tuple[dict[str, str], Callable[[str, str], object]]:
    """Resolve one host launch's child environment and default-settings reader."""
    environment = native_child_environment(environ, node=node, timezone=timezone)
    load_meiva_env(environment, home=Path(environment.get("MEIVA_HOME") or home))
    return environment, environment_field_reader(environment)


def meiva_harness_configs(
    config: _HostConfig,
    *,
    home: Path,
    executable: str,
    environ: Mapping[str, str],
    rng: random.Random,
    runner_provider_environment: Mapping[str, str],
    timezone: str,
    darwin: bool,
) -> dict[UUID, MeivaHarnessConfig]:
    del rng
    entries = [entry for entry in config.agents if entry.activate and entry.native is not None]
    if not entries:
        return {}
    environment, read_default = resolve_harness_environment(
        environ, node=config.node, timezone=timezone, home=home
    )
    catalog = build_model_catalog(home=home)
    profiles: dict[tuple[str, str | None], AgentSlices] = {}
    disabled_sdk = _UNAVAILABLE_SDK + (
        _LEGACY_SDK if config.enable_sdk else ("agents", "self", "ui")
    )
    executable_path = Path(executable)
    if not executable_path.is_absolute():
        raise ValueError("Meiva harness executable must be an absolute path")
    configs: dict[UUID, MeivaHarnessConfig] = {}
    for entry in entries:
        native, model = entry.native, entry.model
        if native is None or model is None:
            raise ValueError("Native requires its explicit prefix profile and model")
        slices = _entry_slices(
            entry,
            model=model,
            profiles=profiles,
            disabled_sdk=disabled_sdk,
            read_default=read_default,
        )
        workspace = require_external_directory(entry.workspace, home=home)
        key_file, key, unavailable = _model_source(
            entry,
            model=model,
            catalog=catalog,
            home=home,
            runner_provider_environment=runner_provider_environment,
        )
        configs[entry.agent] = MeivaHarnessConfig(
            agent=entry.agent,
            thread_id=native.thread_id,
            workspace=workspace,
            meiva_home=home,
            database=home / "state" / "agents" / str(entry.agent) / HARNESS_DB_FILENAME,
            executable=executable_path,
            node=config.node,
            darwin=darwin,
            environment=dict(environment),
            settings=_resolved_settings(slices),
            model=model,
            model_key_file=key_file,
            model_key=key,
            model_unavailable_reason=unavailable,
            llm_override="",
            sdk_disable=disabled_sdk,
            birth_label=entry.birth_label(),
        )
    return configs


__all__ = [
    "managed_model_keys",
    "meiva_harness_configs",
    "native_child_environment",
    "resolve_harness_environment",
]
