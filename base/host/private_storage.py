"""Owner-only local storage helpers for secrets and uploaded user files."""

from __future__ import annotations

import errno
import os
import stat
import tempfile
from pathlib import Path

from base.paths.private_dir import (
    ensure_private_dir,
    is_foreign_owned,
    private_path_error,
)


def open_private_file(path: str, flags: int) -> int:
    fd = os.open(path, (flags & ~os.O_TRUNC) | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or is_foreign_owned(info):
            raise OSError(errno.EPERM, "expected a regular, owner-owned and unshared file", path)  # noqa: TRY301
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
    except OSError:
        os.close(fd)
        raise
    return fd


def _file_refusal(current: os.stat_result) -> str | None:
    """Why a private-file candidate is unusable, or None (see `base.paths.private_dir.dir_refusal`)."""
    if stat.S_ISLNK(current.st_mode):
        return "is a symlink"
    if not stat.S_ISREG(current.st_mode):
        return "is not a regular file"
    return None


def _repair_regular_file(path: Path, current: os.stat_result) -> None:
    desired = 0o700 if current.st_mode & stat.S_IXUSR else 0o600
    if stat.S_IMODE(current.st_mode) != desired:
        path.chmod(desired)


def ensure_private_file(path: Path) -> None:
    """Repair an existing regular file to owner-only mode; ignore a missing file."""
    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    refusal = _file_refusal(current)
    if refusal is not None:
        raise private_path_error(path, refusal)
    _repair_regular_file(path, current)


def _open_temporary(path: Path) -> tuple[int, Path]:
    fd, raw_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    return fd, Path(raw_path)


def write_private_bytes(path: Path, data: bytes) -> None:
    """Atomically replace `path` with owner-only `data` in its private directory."""
    ensure_private_dir(path.parent)
    fd, temporary = _open_temporary(path)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as file:
            fd = -1
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)  # noqa: PTH105 — explicit atomic replacement primitive
        ensure_private_file(path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if fd != -1:
            os.close(fd)
        temporary.unlink(missing_ok=True)
