"""Facts and decisions a host start takes before it serves: its boot identity and its stdio."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "STDERR_ROTATE_BYTES",
    "HostBoot",
    "foreign_stdio_refusal",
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


def foreign_stdio_refusal(streams: Mapping[str, Path | None], home: Path) -> str | None:
    """The refusal line for a stdio stream that is a regular file outside `home`, or None.

    `streams` maps a stream name to the real path of the regular file it writes, or None when it
    is not a regular file (a tty, pipe, socket, `/dev/null` or the journal), which is allowed. A
    host whose stderr lands in another home's log mixes two hosts' crash output in one file.
    """
    for name, path in streams.items():
        if path is not None and not path.is_relative_to(home):
            return f"refusing to start: {name} writes {path}, which is outside the host home {home}"
    return None
