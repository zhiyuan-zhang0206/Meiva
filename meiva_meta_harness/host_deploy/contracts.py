from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from base.host.env.process_lifecycle import DeployOperation
from meiva_meta_harness.host.host_bootstrap import host_config_path

_NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

Monotonic = Callable[[], float]
Sleep = Callable[[float], None]


class SubprocessRunner(Protocol):
    def __call__(
        self,
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]: ...


class DeploymentMode(StrEnum):
    """How a host turns a release into running services."""

    PROCESS = "process"
    OCI = "oci"


def resolve_host_config_path(home: Path) -> Path:
    """The host startup config: host.json."""
    return host_config_path(home)


@dataclass(frozen=True, slots=True)
class HostLayout:
    host_home: Path

    @property
    def bin_dir(self) -> Path:
        return self.host_home / "bin"

    @property
    def releases_dir(self) -> Path:
        return self.host_home / "releases"

    @property
    def current_link(self) -> Path:
        return self.host_home / "current"

    @property
    def previous_link(self) -> Path:
        return self.host_home / "previous"

    @property
    def config_path(self) -> Path:
        return resolve_host_config_path(self.host_home)

    @property
    def state_dir(self) -> Path:
        return self.host_home / "state"

    @property
    def deploy_runs_dir(self) -> Path:
        return self.state_dir / "deploy-runs"

    @property
    def deploy_staging_dir(self) -> Path:
        return self.state_dir / "deploy-staging"


@dataclass(frozen=True, slots=True)
class PruneResult:
    releases_dir: str
    kept: tuple[str, ...]
    removed: tuple[str, ...]
    protected: tuple[str, ...]
    dry_run: bool


def validate_node_name(node_name: str) -> str:
    if not _NODE_NAME_RE.fullmatch(node_name) or ".." in node_name:
        raise ValueError(f"Invalid node name: {node_name!r}")
    return node_name


def validate_release_id(release_id: str) -> str:
    if not _SHA_RE.fullmatch(release_id) or ".." in release_id:
        raise ValueError(f"Invalid release_id: {release_id!r}")
    return release_id
