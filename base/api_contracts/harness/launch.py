"""The closed launch spec the host writes for one ``meiva_harness`` process."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from base.api_contracts.harness.version import HarnessVersion
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.host.env.credential_contract import FORBIDDEN_ENV_NAMES


class HarnessLaunchSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    version: HarnessVersion
    agent: UUID
    thread_id: Annotated[str, Field(min_length=1)]
    """The key of the Agent's conversation thread in its checkpoint store; not its identity."""
    workspace: Path
    user_home: Path
    meiva_home: Path
    host_home: Path
    node: str = Field(min_length=1)
    darwin: bool
    environment: dict[str, str] = Field(repr=False)
    settings: dict[str, JsonValue]
    model: str = Field(min_length=1)
    credentials_file: Path | None = None
    credentials_uid: int | None = None
    llm_override: str = ""
    host_sdk_socket: Path | None = None
    sdk_disable: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_paths(self) -> Self:
        if HOST_SDK_SOCKET_ENV in self.environment:
            raise ValueError(
                f"launch spec environment must not carry {HOST_SDK_SOCKET_ENV}; use host_sdk_socket"
            )
        for name, path in (
            ("workspace", self.workspace),
            ("user_home", self.user_home),
            ("meiva_home", self.meiva_home),
            ("host_home", self.host_home),
            ("credentials_file", self.credentials_file),
            ("host_sdk_socket", self.host_sdk_socket),
        ):
            if path is not None and not path.is_absolute():
                raise ValueError(f"launch spec {name} must be an absolute path")
        if (self.credentials_file is None) != (self.credentials_uid is None):
            raise ValueError("launch spec requires credentials_file and credentials_uid together")
        if self.credentials_uid is not None and self.credentials_uid < 0:
            raise ValueError("launch spec credentials_uid must not be negative")
        leaked = sorted(set(self.environment) & FORBIDDEN_ENV_NAMES)
        if leaked:
            raise ValueError(f"launch spec environment carries forbidden keys: {leaked}")
        return self


def dump_launch_spec(spec: HarnessLaunchSpec) -> bytes:
    return json.dumps(spec.model_dump(mode="json"), sort_keys=True, allow_nan=False).encode("utf-8")


__all__ = [
    "HarnessLaunchSpec",
    "dump_launch_spec",
]
