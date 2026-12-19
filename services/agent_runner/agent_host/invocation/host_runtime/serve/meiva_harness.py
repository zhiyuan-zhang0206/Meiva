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

from base.config.environment_read import field_defaults
from base.host.credentials import CREDENTIAL_NAMES, WEB_CREDENTIAL_NAMES, HostCredentials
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
from base.lm.catalog import ModelCatalog
from base.lm.providers.registry import build_model_catalog
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.meiva_harness.record import HARNESS_DB_FILENAME

from ..config import AgentConfig, require_external_directory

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
    model: str,
    catalog: ModelCatalog,
    credentials: HostCredentials,
) -> tuple[str | None, str | None]:
    alias = _model_key_alias(model, catalog)
    if alias is None:
        return None, f"native model {model} is not in the configured catalog"
    key = credentials.get(alias)
    if not key:
        return None, f"missing model credential {alias} for {model}"
    return key, None


def _harness_provider_keys(credentials: HostCredentials) -> dict[str, str]:
    excluded = {"CLAUDE_CODE_OAUTH_TOKEN"} | WEB_CREDENTIAL_NAMES
    return {
        name: value
        for name, value in credentials.secrets.items()
        if name in CREDENTIAL_NAMES and name not in excluded and value
    }


def code_default_reader() -> Callable[[str, str], object]:
    defaults = field_defaults(FIELD_DOMAINS)

    def read(_domain: str, name: str) -> object:
        return defaults[name]

    return read


def meiva_harness_configs(
    config: _HostConfig,
    *,
    home: Path,
    executable: str,
    environ: Mapping[str, str],
    rng: random.Random,
    credentials: HostCredentials,
    timezone: str,
    darwin: bool,
) -> dict[UUID, MeivaHarnessConfig]:
    del rng
    entries = [entry for entry in config.agents if entry.activate and entry.native is not None]
    if not entries:
        return {}
    environment = native_child_environment(environ, node=config.node, timezone=timezone)
    read_default = code_default_reader()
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
        key, unavailable = _model_source(model, catalog=catalog, credentials=credentials)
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
            model_key=key,
            model_unavailable_reason=unavailable,
            provider_keys=_harness_provider_keys(credentials),
            llm_override="",
            sdk_disable=disabled_sdk,
            birth_label=entry.birth_label(),
        )
    return configs


__all__ = [
    "code_default_reader",
    "meiva_harness_configs",
    "native_child_environment",
]
