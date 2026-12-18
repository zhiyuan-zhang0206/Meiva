"""The host start's stdio: rotate launchd's stderr file."""

from __future__ import annotations

import fcntl
import os
import stat
import sys
from pathlib import Path

__all__ = ["regular_file_path", "rotate_stderr_file"]

_PATH_MAX = 1024


def regular_file_path(fd: int) -> Path | None:
    """The real path of the regular file open on `fd`, or None when `fd` is not one (or closed)."""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
    except OSError:
        return None
    # meiva:note
    # darwin's kernel answers `F_GETPATH`; Linux has no such fcntl and exposes the path at
    # `/proc/self/fd/<n>`. The lookup follows what the kernel offers.
    get_path: int | None = getattr(fcntl, "F_GETPATH", None)
    if get_path is not None:
        raw = fcntl.fcntl(fd, get_path, bytes(_PATH_MAX))
        opened = os.fsdecode(raw.split(b"\0", 1)[0])
    else:
        opened = str(Path(f"/proc/self/fd/{fd}").readlink())
    return Path(os.path.realpath(opened))


def rotate_stderr_file(limit_bytes: int) -> Path | None:
    """Move an oversized stderr file to `<name>.1` and point fd 2 at a fresh file at its path.

    Renaming alone keeps the process writing the renamed inode, so the fresh file is `dup2`ed onto
    fd 2, and onto fd 1 when fd 1 is the same file. Returns the rotated path, or None when stderr
    is not a regular file or is within the limit.
    """
    path = regular_file_path(2)
    if path is None:
        return None
    current = os.fstat(2)
    if current.st_size <= limit_bytes:
        return None
    rotated = path.with_name(path.name + ".1")
    _ = sys.stderr.flush()
    _ = sys.stdout.flush()
    _ = path.replace(rotated)
    fresh = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        same_stdout = _is_same_file(1, current)
        _ = os.dup2(fresh, 2)
        if same_stdout:
            _ = os.dup2(fresh, 1)
    finally:
        os.close(fresh)
    return rotated


def _is_same_file(fd: int, other: os.stat_result) -> bool:
    try:
        return os.path.samestat(os.fstat(fd), other)
    except OSError:
        return False
