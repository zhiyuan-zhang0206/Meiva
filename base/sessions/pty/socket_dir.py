"""The ownership check on the shared fallback socket directory.

A home too long for ``sun_path`` puts the pty-sessions socket in the user's
``/tmp/meiva-pty-<uid>`` (`paths.fallback_dir`). ``/tmp`` is world-writable, so
another local user can create that directory first, or plant a socket in it, and
answer the service's clients. The service and every client therefore require the
directory to be a real directory this user owns with mode exactly 0700, and the
socket to be a real socket this user owns, before they bind or dial. A mismatch
is never repaired or routed around: the operator removes or fixes the path by hand.

The directory and the uid are parameters, so a test points both at its own tmp
directory; `paths` binds them to ``/tmp/meiva-pty-<uid>`` and ``os.getuid()``.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

PRIVATE_DIR_MODE = 0o700


class UnsafeSocketPathError(RuntimeError):
    """The fallback socket directory or socket is not this user's private one.

    Not an `OSError`, so a client never reads it as a service that is merely down.
    """


def _kind(info: os.stat_result) -> str:
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if stat.S_ISSOCK(info.st_mode):
        return "socket"
    if stat.S_ISREG(info.st_mode):
        return "regular file"
    return "special file"


def _actual(info: os.stat_result) -> str:
    return f"{_kind(info)} owned by uid {info.st_uid} with mode {stat.S_IMODE(info.st_mode):04o}"


def dir_error(directory: Path, info: os.stat_result, *, uid: int) -> UnsafeSocketPathError | None:
    """Why `info` (an lstat of `directory`) is not this user's private socket directory, or None."""
    if (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == uid
        and stat.S_IMODE(info.st_mode) == PRIVATE_DIR_MODE
    ):
        return None
    return UnsafeSocketPathError(
        f"pty-sessions socket directory {directory} must be a directory owned by uid {uid} "
        f"with mode 0700, but it is a {_actual(info)}. Another local user may have created it "
        f"to impersonate the service. Inspect it, then have its owner or root remove it (`rm -r {directory}`) or, "
        f"if it is yours, `chmod 700 {directory}`; the service recreates it on its next start."
    )


def socket_error(
    socket_path: Path, info: os.stat_result, *, uid: int
) -> UnsafeSocketPathError | None:
    """Why `info` (an lstat of `socket_path`) is not a socket this user owns, or None."""
    if stat.S_ISSOCK(info.st_mode) and info.st_uid == uid:
        return None
    return UnsafeSocketPathError(
        f"pty-sessions socket {socket_path} must be a socket owned by uid {uid}, but it is a "
        f"{_actual(info)}. Stop the pty-sessions service, inspect and remove the path "
        f"(`rm {socket_path}`), then start the service again."
    )


# meiva:note
# Create `directory` owner-only, or require that it already is; the service calls it before
# binding. A directory this call creates is chmod-ed to 0700 against the umask; one that already
# exists (including one a racing process created first) is only checked, never repaired.
def ensure_private_socket_dir(directory: Path, *, uid: int) -> Path:
    try:
        directory.mkdir(mode=PRIVATE_DIR_MODE)
    except FileExistsError:
        created = False
    else:
        created = True
    if created:
        directory.chmod(PRIVATE_DIR_MODE)
    error = dir_error(directory, os.lstat(directory), uid=uid)
    if error is not None:
        raise error
    return directory


# meiva:note
# Require a socket under the fallback directory `fallback` (and the directory itself) to be this
# user's before a client dials it; a socket elsewhere (the home's own run directory) is not checked.
# A directory or socket that does not exist raises `FileNotFoundError`, which a client reads as
# a service that is not running.
def check_fallback_socket(socket_path: Path, *, fallback: Path, uid: int) -> None:
    if socket_path.parent != fallback:
        return
    error = dir_error(fallback, os.lstat(fallback), uid=uid) or socket_error(
        socket_path, os.lstat(socket_path), uid=uid
    )
    if error is not None:
        raise error
