"""The files a harness process was started from, to tell whether an update replaced them."""

from __future__ import annotations

from contextlib import suppress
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
    """The binary of the CLI that `pid` was started for.

    A launcher script starts it in its own place, or as a child and waits for it: npm's `codex.js`
    does the second on a Node without `process.execve`.
    """
    if pid is None:
        return None
    try:
        process = psutil.Process(pid)
        while (child := _launched(process)) is not None:
            process = child
        path = process.exe()
    except psutil.Error:
        return None
    return FileIdentity.of(Path(path)) if path else None


def _launched(process: psutil.Process) -> psutil.Process | None:
    """The child that `process` passed its own arguments on to, which no helper of a CLI gets."""
    given = process.cmdline()
    for child in process.children():
        with suppress(psutil.Error):
            passed = child.cmdline()[1:]
            if passed and given[-len(passed) :] == passed:
                return child
    return None


def _state(path: Path) -> tuple[int, int, int, int] | None:
    try:
        found = path.stat()
    except OSError:
        return None
    return found.st_dev, found.st_ino, found.st_mtime_ns, found.st_size
