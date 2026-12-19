"""Host-resolved launch configuration for one Agent's Meiva Harness processes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from pydantic import JsonValue

from base.host.credentials import CREDENTIAL_NAMES
from base.host.env.processes import ProcessKind, with_launch_facts
from services.meiva_harness.launch_spec import HarnessLaunchSpec


@dataclass(frozen=True, slots=True)
class MeivaHarnessConfig:
    """Everything the host resolved once for one Agent's Meiva Harness processes."""

    agent: UUID
    thread_id: int
    workspace: Path
    user_home: Path
    meiva_home: Path
    database: Path
    executable: Path
    node: str
    darwin: bool
    environment: Mapping[str, str] = field(repr=False)
    settings: Mapping[str, JsonValue]
    model: str
    model_unavailable_reason: str | None = None
    credentials_file: Path | None = None
    credentials_uid: int | None = None
    llm_override: str = ""
    sdk_disable: tuple[str, ...] = ()
    birth_label: str | None = None
    context_window: int | None = None

    def __post_init__(self) -> None:
        for name, path in (
            ("workspace", self.workspace),
            ("user_home", self.user_home),
            ("meiva_home", self.meiva_home),
            ("database", self.database),
            ("executable", self.executable),
            ("credentials_file", self.credentials_file),
        ):
            if path is not None and not path.is_absolute():
                raise ValueError(f"Meiva harness {name} must be an absolute path")
        if (self.credentials_file is None) != (self.credentials_uid is None):
            raise ValueError("Meiva harness requires credentials_file and credentials_uid together")
        if self.credentials_uid is not None and self.credentials_uid < 0:
            raise ValueError("Meiva harness credentials_uid must not be negative")
        if self.model_unavailable_reason is None and self.credentials_file is None:
            raise ValueError(
                "Meiva harness requires a credentials file or an unavailable model reason"
            )
        leaked = sorted(set(self.environment) & CREDENTIAL_NAMES)
        if leaked:
            raise ValueError(f"Meiva harness environment carries credentials: {leaked}")

    def launch_spec(self, *, host_sdk_socket: Path | None) -> HarnessLaunchSpec:
        environment = with_launch_facts(
            ProcessKind.MEIVA_HARNESS,
            self.environment,
            {} if host_sdk_socket is None else {"MEIVA_HOST_SDK_SOCKET": str(host_sdk_socket)},
        )
        return HarnessLaunchSpec.model_validate(
            {
                "version": 1,
                "agent": self.agent,
                "thread_id": self.thread_id,
                "workspace": self.workspace,
                "user_home": self.user_home,
                "meiva_home": self.meiva_home,
                "database": self.database,
                "executable": self.executable,
                "node": self.node,
                "darwin": self.darwin,
                "environment": environment,
                "settings": dict(self.settings),
                "model": self.model,
                "model_unavailable_reason": self.model_unavailable_reason,
                "credentials_file": self.credentials_file,
                "credentials_uid": self.credentials_uid,
                "llm_override": self.llm_override,
                "host_sdk_socket": host_sdk_socket,
                "sdk_disable": self.sdk_disable,
            }
        )


__all__ = ["MeivaHarnessConfig"]
