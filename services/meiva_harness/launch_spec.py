"""The closed launch spec the host writes for one ``meiva_harness`` process."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from base.api_contracts.runtime_event import MAX_SEQ
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.host.env.processes import FORBIDDEN_ENV_NAMES


class LaunchSpecError(ValueError):
    """The launch spec file is missing, malformed or names unusable inputs."""


class HarnessLaunchSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Literal[1] = 1
    agent: UUID
    thread_id: Annotated[int, Field(gt=0, le=MAX_SEQ)]
    workspace: Path
    user_home: Path
    meiva_home: Path
    host_home: Path
    database: Path
    executable: Path
    node: str = Field(min_length=1)
    darwin: bool
    environment: dict[str, str] = Field(repr=False)
    settings: dict[str, JsonValue]
    model: str = Field(min_length=1)
    model_unavailable_reason: str | None = None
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
            ("database", self.database),
            ("executable", self.executable),
            ("credentials_file", self.credentials_file),
            ("host_sdk_socket", self.host_sdk_socket),
        ):
            if path is not None and not path.is_absolute():
                raise ValueError(f"launch spec {name} must be an absolute path")
        if (self.credentials_file is None) != (self.credentials_uid is None):
            raise ValueError("launch spec requires credentials_file and credentials_uid together")
        if self.credentials_uid is not None and self.credentials_uid < 0:
            raise ValueError("launch spec credentials_uid must not be negative")
        if self.model_unavailable_reason is None and self.credentials_file is None:
            raise ValueError("launch spec requires credentials_file or model_unavailable_reason")
        leaked = sorted(set(self.environment) & FORBIDDEN_ENV_NAMES)
        if leaked:
            raise ValueError(f"launch spec environment carries forbidden keys: {leaked}")
        return self


def load_launch_spec(path: Path) -> HarnessLaunchSpec:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise LaunchSpecError(f"cannot read launch spec {path}: {exc}") from exc
    try:
        return HarnessLaunchSpec.model_validate_json(raw)
    except ValueError as exc:
        raise LaunchSpecError(f"invalid launch spec {path}: {exc}") from exc


def dump_launch_spec(spec: HarnessLaunchSpec) -> bytes:
    return json.dumps(spec.model_dump(mode="json"), sort_keys=True, allow_nan=False).encode("utf-8")


__all__ = [
    "HarnessLaunchSpec",
    "LaunchSpecError",
    "dump_launch_spec",
    "load_launch_spec",
]
