from __future__ import annotations

from pathlib import Path
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

type Port = Annotated[int, Field(ge=1, le=65535)]
type PositiveSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]

DEFAULT_EXTRA_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


def _require_abs_path(value: Path | None, *, field_name: str) -> Path | None:
    if value is not None and not value.is_absolute():
        raise ValueError(f"{field_name} must be an absolute path: {value}")
    return value


class LocalDeployConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    python_bin: Path
    uv_bin: Path
    node_bin: Path | None = None
    pnpm_bin: Path | None = None
    host_label: Annotated[str, Field(min_length=1)]
    web_label: Annotated[str, Field(min_length=1)] | None = None
    browser_port: Port = 8280
    web_port: Port = 8290
    # The Agent Host browser port is the single origin: the web build is same-origin.
    single_origin: bool = False
    keep_releases: Annotated[int, Field(ge=1, le=20)] = 2
    backup_host_db: bool = True
    min_free_mb: Annotated[int, Field(ge=128)] = 2048
    controller_nodes: tuple[Annotated[str, Field(min_length=1)], ...] = ()
    uv_cache_dir: Path | None = None
    pnpm_store_path: Path | None = None
    health_timeout_s: PositiveSeconds = 30.0
    web_health_timeout_s: PositiveSeconds = 30.0
    drain_timeout_s: PositiveSeconds = 120.0
    extra_path: Annotated[str, Field(min_length=1)] = DEFAULT_EXTRA_PATH

    @field_validator("python_bin", "uv_bin")
    @classmethod
    def _validate_required_bin(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError(f"Executable path must be absolute: {value}")
        return value

    @field_validator("node_bin", "pnpm_bin", "uv_cache_dir", "pnpm_store_path")
    @classmethod
    def _validate_optional_path(cls, value: Path | None) -> Path | None:
        return _require_abs_path(value, field_name="deploy path")

    @field_validator("controller_nodes")
    @classmethod
    def _validate_controllers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("controller_nodes must not repeat node IDs")
        if any(any(ch.isspace() for ch in node) for node in value):
            raise ValueError("controller_nodes entries must not contain whitespace")
        return value

    @model_validator(mode="after")
    def _validate_web_tools(self) -> Self:
        if self.web_label is not None and (self.node_bin is None or self.pnpm_bin is None):
            raise ValueError("web_label requires node_bin and pnpm_bin")
        return self
