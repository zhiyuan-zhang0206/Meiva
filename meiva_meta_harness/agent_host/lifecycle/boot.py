"""Facts a host start fixes before it serves: its boot identity and its stderr rotation limit."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "STDERR_ROTATE_BYTES",
    "HostBoot",
    "release_of",
]

# meiva:note
# launchd appends the host's stderr to `<host home>/logs/agent-host.err.log` and never rotates it.
# Past this size a host start moves it aside to `<name>.1`.
STDERR_ROTATE_BYTES = 10 * 1024 * 1024


# meiva:note
# One host process start. `boot_id` is minted once per start (`uuid4().hex`); every line of the host
# log carries it. `release` identifies the deployed release or the loaded commit.
@dataclass(frozen=True, slots=True)
class HostBoot:
    boot_id: str
    release: str


def release_of(release_root: Path, commit: str | None) -> str:
    """Identify the deployed release by its directory, or a checkout by its commit."""
    if release_root.parent.name == "releases":
        return release_root.name
    return commit if commit is not None else "unknown"
