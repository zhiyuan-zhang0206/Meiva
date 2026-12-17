"""Which managed services a release diff affects: the rule behind diff-driven restarts.

A release is one tree; each LaunchAgent that runs from it depends on a slice of that tree.
Given the paths that changed between two releases, only the services whose slice changed are
restarted. A release without a previous one, or an explicit force, affects every service.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Final

# The release marker differs on every commit; counting it would restart everything each time.
RELEASE_MARKER: Final[str] = ".meiva-release.json"

_SHARED_BACKEND: Final[tuple[str, ...]] = (
    "base/",
    "pyproject.toml",
    "uv.lock",
    "scripts/host_ops/host_deploy/node_entry.py",
)


@dataclass(frozen=True)
class ManagedService:
    """One repo-backed LaunchAgent and the release paths whose change requires its restart."""

    kind: str
    watch: tuple[str, ...]
    excluded: tuple[str, ...] = ()

    def affected_by(self, path: str) -> bool:
        if any(path.startswith(prefix) for prefix in self.excluded):
            return False
        return any(
            path == rule or (rule.endswith("/") and path.startswith(rule)) for rule in self.watch
        )


MANAGED_SERVICES: Final[tuple[ManagedService, ...]] = (
    ManagedService(
        "host",
        (
            "services/agent_runner/",
            "meiva/",
            "meiva_builtins/",
            *_SHARED_BACKEND,
        ),
        excluded=("services/agent_runner/pty_sessions/",),
    ),
    ManagedService("web", ("ui/web/", "scripts/host_ops/host_deploy/web_entry.py")),
    ManagedService("browser", ("services/desktop/browser/", *_SHARED_BACKEND)),
    ManagedService("browser-mcp", ("services/desktop/browser/", *_SHARED_BACKEND)),
    ManagedService("computer-mcp", ("services/desktop/computer/", *_SHARED_BACKEND)),
    ManagedService("pty-sessions", ("services/agent_runner/pty_sessions/", *_SHARED_BACKEND)),
)


def affected_services(
    changed_paths: Iterable[str] | None,
    installed: Collection[str],
    *,
    force_restart_all: bool = False,
) -> tuple[str, ...]:
    """Installed service kinds to restart, in `MANAGED_SERVICES` order.

    `changed_paths=None` means there is no previous release to diff against.
    """
    candidates = [service for service in MANAGED_SERVICES if service.kind in installed]
    if force_restart_all or changed_paths is None:
        return tuple(service.kind for service in candidates)
    paths = [path for path in changed_paths if path != RELEASE_MARKER]
    return tuple(
        service.kind for service in candidates if any(service.affected_by(path) for path in paths)
    )
