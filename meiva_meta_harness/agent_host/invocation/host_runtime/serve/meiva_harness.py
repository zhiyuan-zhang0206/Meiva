"""Build the host-side launch configuration for each Meiva Harness Agent."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol
from uuid import UUID

from base.host.env.agent_slices import AgentSlices
from base.host.env.processes import ProcessHomes
from meiva_meta_harness.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
    resolved_settings,
)

from ..config import AgentConfig, require_external_directory

# meiva:note
# `meiva.self.compact(summary)` ends the turn, but no code delivers its summary to the next one:
# the Agent would lose the turn and keep its whole history. It stays off until the Meiva Harness
# loop has a way to apply it.
_COMPACT_WITHOUT_DELIVERY = ("self.compact",)
# These call the Host over its SDK socket, which a Host with `enable_sdk` off does not open.
_NEEDS_HOST_SDK = ("agents", "schedules", "self", "ui")


class _HostConfig(Protocol):
    @property
    def agents(self) -> Sequence[AgentConfig]: ...

    @property
    def node(self) -> str: ...

    @property
    def enable_sdk(self) -> bool: ...

    @property
    def credentials_file(self) -> Path | None: ...

    @property
    def meiva_harness_executable(self) -> Path | None: ...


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
    homes: ProcessHomes,
    executable: Path,
    environment: Mapping[str, str],
    credentials_path: Path | None,
    credentials_uid: int,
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
    workspace = require_external_directory(entry.workspace, home=homes.host_home)
    return MeivaHarnessConfig(
        agent=entry.agent,
        thread_id=profile.thread_id,
        workspace=workspace,
        user_home=homes.user_home,
        meiva_home=homes.meiva_home,
        host_home=homes.host_home,
        executable=executable,
        node=config.node,
        darwin=darwin,
        environment=dict(environment),
        settings=resolved_settings(slices),
        model=model,
        credentials_file=credentials_path,
        credentials_uid=None if credentials_path is None else credentials_uid,
        llm_override="",
        sdk_disable=disabled_sdk,
        birth_label=entry.label,
    )


def meiva_harness_configs(
    config: _HostConfig,
    *,
    homes: ProcessHomes,
    environment: Mapping[str, str],
    credentials_uid: int,
    darwin: bool,
) -> dict[UUID, MeivaHarnessConfig]:
    entries = [
        entry for entry in config.agents if entry.activate and entry.meiva_harness is not None
    ]
    if not entries:
        return {}
    executable = config.meiva_harness_executable
    if executable is None:
        raise ValueError("Meiva Harness requires its configured executable")
    profiles: dict[tuple[str, str | None], AgentSlices] = {}
    disabled_sdk = _COMPACT_WITHOUT_DELIVERY if config.enable_sdk else _NEEDS_HOST_SDK
    return {
        entry.agent: _entry_harness_config(
            entry,
            config=config,
            homes=homes,
            executable=executable,
            environment=environment,
            credentials_path=_credentials_path(config, homes.host_home),
            credentials_uid=credentials_uid,
            profiles=profiles,
            disabled_sdk=disabled_sdk,
            darwin=darwin,
        )
        for entry in entries
    }


__all__ = [
    "meiva_harness_configs",
]
