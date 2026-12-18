"""Facts a host start fixes before it serves: its boot identity and its stderr rotation limit."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "STDERR_ROTATE_BYTES",
    "HostBoot",
]

# meiva:note
# launchd appends the host's stderr to `<host home>/logs/agent-host.err.log` and never rotates it.
# Past this size a host start moves it aside to `<name>.1`.
STDERR_ROTATE_BYTES = 10 * 1024 * 1024


# meiva:note
# One host process start. `boot_id` is minted once per start (`uuid4().hex`); every line of the host
# log and the start's `host_lifecycle` row carry it, so a reader tells two starts apart without
# guessing from timestamps. `release` is `host_lifecycle.release_of`: the `releases/<release_id>`
# the start runs from, else the loaded commit, else `unknown`.
@dataclass(frozen=True, slots=True)
class HostBoot:
    boot_id: str
    release: str
