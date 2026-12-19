"""Host-resolved launch configuration for one Agent's Meiva Harness processes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from pydantic import JsonValue

from services.meiva_harness.launch_spec import HarnessLaunchSpec


@dataclass(frozen=True, slots=True)
class MeivaHarnessConfig:
    """Everything the host resolved once for one Agent's Meiva Harness processes."""

    agent: UUID
    thread_id: int
    workspace: Path
    meiva_home: Path
    database: Path
    executable: Path
    node: str
    darwin: bool
    environment: Mapping[str, str] = field(repr=False)
    settings: Mapping[str, JsonValue]
    model: str
    model_key_file: Path | None = None
    model_key: str | None = field(default=None, repr=False)
    model_unavailable_reason: str | None = None
    provider_keys: Mapping[str, str] = field(default_factory=dict[str, str], repr=False)
    llm_override: str = ""
    sdk_disable: tuple[str, ...] = ()
    birth_label: str | None = None
    context_window: int | None = None

    def __post_init__(self) -> None:
        for name, path in (
            ("workspace", self.workspace),
            ("meiva_home", self.meiva_home),
            ("database", self.database),
            ("executable", self.executable),
            ("model_key_file", self.model_key_file),
        ):
            if path is not None and not path.is_absolute():
                raise ValueError(f"Meiva harness {name} must be an absolute path")
        sources = (
            int(self.model_key_file is not None)
            + int(self.model_key is not None)
            + int(self.model_unavailable_reason is not None)
        )
        if sources != 1:
            raise ValueError(
                "Meiva harness requires exactly one model credential source or unavailability"
            )

    def launch_spec(
        self, *, host_sdk_socket: Path | None, model_key_file: Path | None
    ) -> HarnessLaunchSpec:
        key_file = self.model_key_file if model_key_file is None else model_key_file
        return HarnessLaunchSpec.model_validate(
            {
                "version": 1,
                "agent": self.agent,
                "thread_id": self.thread_id,
                "workspace": self.workspace,
                "meiva_home": self.meiva_home,
                "database": self.database,
                "executable": self.executable,
                "node": self.node,
                "darwin": self.darwin,
                "environment": dict(self.environment),
                "settings": dict(self.settings),
                "model": self.model,
                "model_key_file": key_file,
                "model_unavailable_reason": self.model_unavailable_reason,
                "provider_keys": dict(self.provider_keys),
                "llm_override": self.llm_override,
                "host_sdk_socket": host_sdk_socket,
                "sdk_disable": self.sdk_disable,
            }
        )


__all__ = ["MeivaHarnessConfig"]
