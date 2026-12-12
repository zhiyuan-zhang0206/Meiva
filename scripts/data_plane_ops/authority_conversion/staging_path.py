from __future__ import annotations

import os
import stat
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from base.paths.private_dir import dir_refusal
from scripts.data_plane_ops.authority_conversion.source import CutError


@dataclass(frozen=True, slots=True)
class StagingDirectory:
    path: Path
    fd: int
    parent: StagingDirectory | None

    def verify(self) -> None:
        if self.parent is not None:
            self.parent.verify()
        named = self.path.lstat()
        if not os.path.samestat(named, os.fstat(self.fd)) or stat.S_IMODE(named.st_mode) != 0o700:
            raise CutError(f"staging directory {self.path} changed after verification")


@contextmanager
def staging_directory(
    path: Path, *, parent: StagingDirectory | None = None, create: bool = False
) -> Generator[StagingDirectory]:
    if parent is None:
        path = path.parent.resolve(strict=True) / path.name
        name, parent_fd = str(path), None
    else:
        parent.verify()
        name, parent_fd = path.name, parent.fd
        path = parent.path / name
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        if not create:
            raise
        with suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    refusal = dir_refusal(named)
    if refusal is not None:
        raise CutError(f"staging directory {path} {refusal}")
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        held = os.fstat(fd)
        if not os.path.samestat(named, held):
            raise CutError(f"staging directory {path} changed while opening")
        if create and stat.S_IMODE(held.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
        directory = StagingDirectory(path, fd, parent)
        directory.verify()
        yield directory
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True)
class StagingDatabase:
    directory: StagingDirectory
    fd: int

    @property
    def path(self) -> Path:
        return self.directory.path / "agent.db"

    def verify(self, connected: Path) -> None:
        if connected != self.path:
            raise CutError("SQLite opened a database outside its verified staging path")
        self.directory.verify()
        named = _regular_entry(self.directory, self.path.name)
        if named is None or not os.path.samestat(named, os.fstat(self.fd)):
            raise CutError(f"staging file {self.path.name} changed after verification")
        for sidecar in ("agent.db-wal", "agent.db-shm", "agent.db-journal"):
            _ = _regular_entry(self.directory, sidecar)


def _regular_entry(directory: StagingDirectory, name: str) -> os.stat_result | None:
    try:
        entry = os.stat(name, dir_fd=directory.fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise CutError(f"staging file {name} must be a regular file with one link")
    return entry


@contextmanager
def staging_database(directory: StagingDirectory, *, create: bool) -> Generator[StagingDatabase]:
    directory.verify()
    name = "agent.db"
    named = _regular_entry(directory, name)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if create and named is None:
        fd = os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory.fd)
    else:
        fd = os.open(name, flags, dir_fd=directory.fd)
    try:
        database = StagingDatabase(directory, fd)
        if named is not None and not os.path.samestat(named, os.fstat(fd)):
            raise CutError(f"staging file {name} changed while opening")
        database.verify(database.path)
        yield database
    finally:
        os.close(fd)
