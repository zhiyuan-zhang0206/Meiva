from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

_NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

Clock = Callable[[], datetime]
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
    ) -> tuple[int, str]: ...


UrlProbe = Callable[[str, float], bool]
HealthProbe = Callable[[str, float], tuple[bool, str | None]]
DetachedSpawner = Callable[[Sequence[str], Path], int]
PathLookup = Callable[[str], str | None]
DiskFreeLookup = Callable[[Path], int]


def resolve_host_config_path(home: Path) -> Path:
    """The host startup config: host.json, or the legacy node.json while only that exists."""
    canonical = home / "host.json"
    legacy = home / "node.json"
    return canonical if canonical.exists() or not legacy.exists() else legacy


@dataclass(frozen=True, slots=True)
class HostLayout:
    host_home: Path

    @property
    def bin_dir(self) -> Path:
        return self.host_home / "bin"

    @property
    def node_entry_script(self) -> Path:
        return self.bin_dir / "node_entry.py"

    @property
    def web_entry_script(self) -> Path:
        return self.bin_dir / "web_entry.py"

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
    def logs_dir(self) -> Path:
        return self.host_home / "logs"

    @property
    def deploy_runs_dir(self) -> Path:
        return self.state_dir / "deploy-runs"

    @property
    def deploy_staging_dir(self) -> Path:
        return self.state_dir / "deploy-staging"

    @property
    def deploy_artifacts_dir(self) -> Path:
        return self.state_dir / "deploy-artifacts"

    @property
    def backups_dir(self) -> Path:
        return self.state_dir / "backups"

    @property
    def web_dir(self) -> Path:
        return self.host_home / "web"

    @property
    def web_releases_dir(self) -> Path:
        return self.web_dir / "releases"

    @property
    def web_current_link(self) -> Path:
        return self.web_dir / "current"

    @property
    def web_previous_link(self) -> Path:
        return self.web_dir / "previous"


@dataclass(frozen=True, slots=True)
class DeployResult:
    release_id: str
    status: str
    current_target: str | None
    previous_target: str | None
    backup_dir: str | None
    message: str


@dataclass(frozen=True, slots=True)
class PruneResult:
    releases_dir: str
    kept: tuple[str, ...]
    removed: tuple[str, ...]
    protected: tuple[str, ...]
    dry_run: bool


@dataclass(frozen=True, slots=True)
class AdoptionAction:
    kind: str
    target: str
    detail: str


@dataclass(frozen=True, slots=True)
class AdoptionReport:
    host_home: str
    node_name: str
    dry_run: bool
    backup_dir: str
    host_plist_path: str
    web_plist_path: str
    actions: tuple[AdoptionAction, ...]
    legacy_staging_warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ActivateSpec:
    release_id: str
    commit_sha: str
    components: tuple[Literal["backend", "web"], ...]
    host_home: str
    config_path: str
    user_home: str
    uid: int
    port: int
    browser_port: int | None
    web_port: int
    host_label: str
    web_label: str | None
    deploy_label: str
    plist_path: str
    drain_timeout_s: float = 120.0
    health_timeout_s: float = 30.0
    web_health_timeout_s: float = 30.0
    keep_releases: int = 2
    backup_host_db: bool = True
    force: bool = False
    darwin: bool = True
    web_unchanged: bool = False


def validate_node_name(node_name: str) -> str:
    if not _NODE_NAME_RE.fullmatch(node_name) or ".." in node_name:
        raise ValueError(f"Invalid node name: {node_name!r}")
    return node_name


def validate_release_id(release_id: str) -> str:
    if not _SHA_RE.fullmatch(release_id) or ".." in release_id:
        raise ValueError(f"Invalid release_id: {release_id!r}")
    return release_id


def format_release_id(
    prefix: str,
    *,
    release_id: str | None = None,
    sha: str | None = None,
    now: datetime,
) -> str:
    if release_id is not None:
        return validate_release_id(release_id)
    if sha is not None:
        cleaned = sha.strip()
        if not _SHA_RE.fullmatch(cleaned) or ".." in cleaned:
            raise ValueError(f"Invalid sha for release_id: {sha!r}")
        return cleaned if cleaned.startswith(prefix) else f"{prefix}{cleaned}"
    return now.astimezone(UTC).strftime(f"{prefix}%Y%m%d-%H%M%SZ")
