"""Build the host-side launch configuration for each Meiva Harness Agent."""

from __future__ import annotations

import json
import random
from collections.abc import Mapping, Sequence
from dataclasses import fields
from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from base.host.credentials import HostCredentials
from base.host.env.agent_env import (
    HARNESS_LAUNCH_ENV_KEYS,
    MEIVA_HOME_ENV,
    ModelOverrides,
)
from base.host.env.agent_slices import (
    SETTING_DOMAINS,
    AgentKernel,
    AgentSlices,
    HistoryDump,
    LlmCallPolicy,
    MemoryRecall,
    Prompt,
    Sandbox,
    SkillRecall,
)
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

    @property
    def credentials_file(self) -> Path | None: ...


def meiva_harness_child_environment(
    environ: Mapping[str, str], *, node: str, timezone: str
) -> dict[str, str]:
    allowed = HARNESS_LAUNCH_ENV_KEYS | {MEIVA_HOME_ENV}
    environment = {key: value for key, value in environ.items() if key in allowed}
    environment["MEIVA_MACHINE_NAME"] = node
    environment["TZ"] = timezone
    return environment


_SETTINGS = TypeAdapter(dict[str, JsonValue])


def _resolved_settings(slices: AgentSlices) -> dict[str, JsonValue]:
    names = set(SETTING_DOMAINS) | set(slices.pins)
    for slice_type in _SLICE_TYPES:
        names.update(field.name for field in fields(slice_type))
    raw = {name: slices.read(SETTING_DOMAINS.get(name, "agent"), name) for name in sorted(names)}
    return _SETTINGS.validate_json(json.dumps(raw, default=str, allow_nan=False))


def _entry_slices(
    entry: AgentConfig,
    *,
    model: str,
    profiles: dict[tuple[str, str | None], AgentSlices],
    disabled_sdk: tuple[str, ...],
) -> AgentSlices:
    scope = (model, entry.reasoning_effort)
    if scope not in profiles:
        profiles[scope] = AgentSlices.resolve(
            {
                "llm_model": model,
                "sdk_disable": disabled_sdk,
                "reasoning_effort": entry.reasoning_effort or "",
            }
        )
    return profiles[scope]


def _model_source(
    model: str,
    catalog: ModelCatalog,
    credentials: HostCredentials,
) -> str | None:
    alias = _model_key_alias(model, catalog)
    if alias is None:
        return f"Meiva Harness model {model} is not in the configured catalog"
    key = credentials.get(alias)
    if not key:
        return f"missing model credential {alias} for {model}"
    return None


def _absolute_executable(executable: str) -> Path:
    path = Path(executable)
    if not path.is_absolute():
        raise ValueError("Meiva Harness executable must be an absolute path")
    return path


def _credentials_path(config: _HostConfig, home: Path) -> Path | None:
    if config.credentials_file is None:
        return None
    path = home / config.credentials_file
    if not path.is_absolute():
        raise ValueError("Meiva Harness credentials file must be an absolute path")
    return path


def _entry_harness_config(
    entry: AgentConfig,
    *,
    config: _HostConfig,
    home: Path,
    executable: Path,
    environment: Mapping[str, str],
    credentials: HostCredentials,
    credentials_path: Path | None,
    credentials_uid: int,
    catalog: ModelCatalog,
    profiles: dict[tuple[str, str | None], AgentSlices],
    disabled_sdk: tuple[str, ...],
    darwin: bool,
) -> MeivaHarnessConfig:
    profile, model = entry.meiva_harness, entry.model
    if profile is None or model is None:
        raise ValueError("Meiva Harness requires its explicit prefix profile and model")
    slices = _entry_slices(
        entry,
        model=model,
        profiles=profiles,
        disabled_sdk=disabled_sdk,
    )
    workspace = require_external_directory(entry.workspace, home=home)
    unavailable = _model_source(model, catalog=catalog, credentials=credentials)
    if unavailable is None and credentials_path is None:
        alias = _model_key_alias(model, catalog)
        unavailable = f"missing model credential {alias} for {model}"
    spec = catalog.models.get(model)
    return MeivaHarnessConfig(
        agent=entry.agent,
        thread_id=profile.thread_id,
        workspace=workspace,
        meiva_home=home,
        database=home / "state" / "agents" / str(entry.agent) / HARNESS_DB_FILENAME,
        executable=executable,
        node=config.node,
        darwin=darwin,
        environment=dict(environment),
        settings=_resolved_settings(slices),
        model=model,
        model_unavailable_reason=unavailable,
        credentials_file=credentials_path,
        credentials_uid=None if credentials_path is None else credentials_uid,
        llm_override="",
        sdk_disable=disabled_sdk,
        birth_label=entry.birth_label(),
        context_window=None if spec is None else spec.context_window,
    )


def meiva_harness_configs(
    config: _HostConfig,
    *,
    home: Path,
    executable: str,
    environ: Mapping[str, str],
    rng: random.Random,
    credentials: HostCredentials,
    credentials_uid: int,
    timezone: str,
    darwin: bool,
) -> dict[UUID, MeivaHarnessConfig]:
    del rng
    entries = [
        entry for entry in config.agents if entry.activate and entry.meiva_harness is not None
    ]
    if not entries:
        return {}
    environment = meiva_harness_child_environment(environ, node=config.node, timezone=timezone)
    catalog = build_model_catalog(home=home)
    profiles: dict[tuple[str, str | None], AgentSlices] = {}
    disabled_sdk = _UNAVAILABLE_SDK + (
        _LEGACY_SDK if config.enable_sdk else ("agents", "self", "ui")
    )
    return {
        entry.agent: _entry_harness_config(
            entry,
            config=config,
            home=home,
            executable=_absolute_executable(executable),
            environment=environment,
            credentials=credentials,
            credentials_path=_credentials_path(config, home),
            credentials_uid=credentials_uid,
            catalog=catalog,
            profiles=profiles,
            disabled_sdk=disabled_sdk,
            darwin=darwin,
        )
        for entry in entries
    }


__all__ = [
    "meiva_harness_child_environment",
    "meiva_harness_configs",
]
