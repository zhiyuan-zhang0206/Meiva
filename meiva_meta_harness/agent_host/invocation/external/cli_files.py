"""The files a harness process was started from, to tell whether an update replaced them."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import psutil


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """One file on disk. A symlink that points elsewhere later does not change it."""

    path: Path
    state: tuple[int, int, int, int] | None

    @classmethod
    def of(cls, path: Path) -> FileIdentity:
        real = path.resolve()
        return cls(real, _state(real))

    @property
    def replaced(self) -> bool:
        return _state(self.path) != self.state


def running_binary(pid: int | None) -> FileIdentity | None:
    """The binary `pid` runs, which a launcher script can have started in its own place."""
    if pid is None:
        return None
    try:
        path = psutil.Process(pid).exe()
    except psutil.Error:
        return None
    return FileIdentity.of(Path(path)) if path else None


def _state(path: Path) -> tuple[int, int, int, int] | None:
    try:
        found = path.stat()
    except OSError:
        return None
    return found.st_dev, found.st_ino, found.st_mtime_ns, found.st_size
