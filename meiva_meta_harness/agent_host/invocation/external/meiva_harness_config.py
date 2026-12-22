"""Host-resolved launch configuration for one Agent's Meiva Harness processes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.launch import HarnessLaunchSpec
from base.host.env.agent_env import ModelOverrides
from base.host.env.agent_slices import (
    SETTING_DOMAINS,
    AgentSlices,
    HistoryDump,
    LlmCallPolicy,
    MemoryRecall,
    Prompt,
    Sandbox,
    SkillRecall,
)
from meiva_meta_harness.agent_host.invocation.provider.prompt_settings import PromptSettings


@dataclass(frozen=True, slots=True)
class MeivaHarnessConfig:
    """Everything the host resolved once for one Agent's Meiva Harness processes."""

    agent: UUID
    thread_id: str
    workspace: Path
    user_home: Path
    meiva_home: Path
    host_home: Path
    executable: Path
    node: str
    darwin: bool
    environment: Mapping[str, str] = field(repr=False)
    settings: PromptSettings
    model: str
    llm_override: str = ""
    sdk_disable: tuple[str, ...] = ()
    label: str | None = None

    def __post_init__(self) -> None:
        _ = self.launch_spec(host_sdk_socket=None)

    @property
    def harness(self) -> Harness:
        return Harness.MEIVA

    @property
    def reasoning_effort(self) -> str | None:
        return self.settings.slices.overrides.reasoning_effort or None

    @property
    def reports_steps(self) -> bool:
        return "ui" not in self.sdk_disable

    def launch_spec(self, *, host_sdk_socket: Path | None) -> HarnessLaunchSpec:
        credentials = self.settings.credentials_file
        return HarnessLaunchSpec(
            version=3,
            agent=self.agent,
            thread_id=self.thread_id,
            workspace=self.workspace,
            user_home=self.user_home,
            meiva_home=self.meiva_home,
            host_home=self.host_home,
            node=self.node,
            darwin=self.darwin,
            environment=dict(self.environment),
            settings=resolved_settings(self.settings.slices),
            model=self.model,
            credentials_file=credentials,
            credentials_uid=None if credentials is None else self.settings.credentials_uid,
            llm_override=self.llm_override,
            host_sdk_socket=host_sdk_socket,
            sdk_disable=self.sdk_disable,
        )


__all__ = ["MeivaHarnessConfig"]


_SLICE_TYPES = (
    Prompt,
    MemoryRecall,
    SkillRecall,
    HistoryDump,
    LlmCallPolicy,
    ModelOverrides,
    Sandbox,
)


_SETTINGS = TypeAdapter(dict[str, JsonValue])


def resolved_settings(slices: AgentSlices) -> dict[str, JsonValue]:
    names = set(SETTING_DOMAINS) | set(slices.pins)
    for slice_type in _SLICE_TYPES:
        names.update(field.name for field in fields(slice_type))
    raw = {name: slices.read(SETTING_DOMAINS.get(name, "agent"), name) for name in sorted(names)}
    return _SETTINGS.validate_json(json.dumps(raw, default=str, allow_nan=False))
