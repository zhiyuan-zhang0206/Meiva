from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

_NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class SubprocessRunner(Protocol):
    def __call__(
        self,
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
    ) -> tuple[int, str]: ...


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
