"""Host-platform facts and POSIX process primitives below the import graph.

Platform predicates query Python's current platform without import-time probes.
"""

from __future__ import annotations

import contextlib
import os
import platform
import sys
import time
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TextIO

from base.native_process.untyped import object_of


@dataclass(frozen=True)
class Platform:
    """The operating-system facts a component branches on (the one definition; `Host.platform` is one)."""

    # `sys.platform` reduced to the two supported systems.
    system: Literal["linux", "darwin"]
    # The hardware name as the OS reports it (`platform.machine()`): "arm64", "x86_64", "aarch64".
    machine: str
    # The running interpreter's absolute path (`sys.executable`).
    executable: str

    def __post_init__(self) -> None:
        if self.system not in ("linux", "darwin"):
            raise ValueError(f"unsupported platform system {self.system!r}: linux or darwin")
        if not self.machine:
            raise ValueError("platform machine is empty")
        if not self.executable:
            raise ValueError("platform executable is empty")

    @classmethod
    def from_sys_platform(cls, sys_platform: str, *, machine: str, executable: str) -> Platform:
        """Build from a `sys.platform` value; anything but macOS and Linux is refused."""
        if sys_platform == "darwin":
            return cls("darwin", machine, executable)
        if sys_platform.startswith("linux"):
            return cls("linux", machine, executable)
        raise ValueError(f"unsupported platform {sys_platform!r}: Meiva runs on macOS and Linux")

    @classmethod
    def current(cls) -> Platform:
        """The platform of this process."""
        return cls.from_sys_platform(
            sys.platform, machine=platform.machine(), executable=sys.executable
        )


# meiva:note
# `is_macos()` and `is_linux()` are the named door to `sys.platform`, not pure functions: each call
# builds `Platform.current()` and so reads the host. The read happens once, there; a caller outside
# a composition root is still reading the environment. They are not listed under
# `[ambient-readers.platform]` yet — naming them would red the ~40 existing call sites — so the
# question "do these two doors converge into the root" belongs to #5701 batch 2.
def is_macos() -> bool:
    """Whether this process runs on macOS, queried directly from Python."""
    return Platform.current().system == "darwin"


def is_linux() -> bool:
    """Whether this process runs on Linux, queried directly from Python."""
    return Platform.current().system == "linux"


# The open-file soft limit a long-lived daemon asks for at start. launchd starts a job at a
# soft limit of 256 (`launchctl limit maxfiles`), too few for a busy Agent Host: its sockets,
# child pipes and the agent databases its roster reads open one after another. On 2026-12-18
# company-air's host failed on SQLite's "unable to open database file", what an open past
# the limit reports. 10240 is macOS's OPEN_MAX, which `setrlimit` accepts under an unlimited
# hard limit; where the hard limit is lower (Linux), the raise stops at it.
DAEMON_FD_LIMIT = 10240


def raise_fd_limit(desired: int) -> int:
    """Raise this process's soft RLIMIT_NOFILE toward `desired`; return the soft limit in force.

    The raise never passes the hard limit and never lowers a soft limit already higher.
    """
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    ceiling = desired if hard == resource.RLIM_INFINITY else min(desired, hard)
    if soft < ceiling:
        resource.setrlimit(resource.RLIMIT_NOFILE, (ceiling, hard))
        return ceiling
    return soft


def pty_max(*, macos: bool | None = None) -> int | None:
    """The system-wide pseudo-terminal ceiling, or None where it does not bind.

    macOS caps the number of allocatable PTYs at `kern.tty.ptmx_max` (default
    511, host-wide, NOT per-process). Every agent shell holds one PTY in its
    session host, so this ceiling — not RAM or the fd limit — is the hard wall
    on a dense single box: past it, session spawn fails with
    "openpty: No such file or directory" / "fork failed: Device not
    configured" and the agent never launches. Unlike the fd limit it cannot be
    raised per-process (`sysctl -w kern.tty.ptmx_max=...`, root, host-wide).

    Returns the sysctl value on macOS, or None on Linux (Linux's
    `kernel.pty.max` defaults to 4096, comfortably above any single-box fleet, so
    it is not a binding constraint here) and on any read failure — callers treat
    None as "no known PTY ceiling to check against".
    """
    on_macos = is_macos() if macos is None else macos
    if not on_macos:
        return None
    import ctypes

    try:
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
        value = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(value))
        rc = object_of(
            libc.sysctlbyname,
            b"kern.tty.ptmx_max",
            ctypes.byref(value),
            ctypes.byref(size),
            None,
            0,
        )
        return value.value if rc == 0 else None
    except (OSError, AttributeError, ValueError):
        return None


class LockTimeoutError(RuntimeError):
    """`file_lock` gave up: another process still held it when the bound expired."""


# How often a bounded wait retries a non-blocking lock attempt.
_LOCK_POLL_S = 0.05


def _take_nonblocking(fd: int) -> bool:
    """One non-blocking attempt at the exclusive lock on `fd`.

    Only contention is caught; broken descriptors and filesystems remain loud.
    """
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    return True


def _monotonic() -> float:
    return time.monotonic()


@contextlib.contextmanager
def bounded_file_lock(path: Path, *, timeout_s: float) -> Generator[Callable[[], float]]:
    """Hold an exclusive lock and yield the remaining seconds on its wait budget."""
    deadline = _monotonic() + timeout_s

    def time_left() -> float:
        return max(0.0, deadline - _monotonic())

    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while not _take_nonblocking(fd):
            remaining = time_left()
            if remaining <= 0:
                raise LockTimeoutError(
                    f"could not take {path} within {timeout_s:g}s — another "
                    f"process holds it; it is released when that process exits"
                )
            time.sleep(min(_LOCK_POLL_S, remaining))
        try:
            yield time_left
        finally:
            with contextlib.suppress(OSError):
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def file_lock(path: Path, *, timeout_s: float | None = None) -> Generator[None]:
    """POSIX exclusive advisory file lock over `path`.

    `timeout_s` bounds the wait and raises `LockTimeoutError` on expiry; the
    unbounded default keeps historical caller behavior. The OS drops the lock
    on process exit, including a crash.
    """
    if timeout_s is not None:
        with bounded_file_lock(path, timeout_s=timeout_s):
            yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    import fcntl

    with path.open("w") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def ensure_line_buffered_stdio(*, streams: Iterable[TextIO] | None = None) -> None:
    """Make this process's stdout line-buffered even when it is a pipe.

    Python line-buffers stdout only when it is a tty; into a pipe it uses an 8 KiB
    block buffer, so a long-running command's own `print()` lines surface all at
    once when it exits. Every detached orchestration session pipes the CLI into
    `tee` (`{ <update command>; } 2>&1 | tee -a <log>`), and the CHILD processes
    it spawns — `uv sync`, the `meiva start` subprocess — write to that same pipe
    unbuffered. The result is a live log that is not merely late but *misordered*:
    on 2026-07-28 a rollout's log showed `meiva start` output and a pin warning with
    no `[update]` header, no pin line and no phase markers above them, which
    reads exactly like a rollout that skipped its orchestration. The parent's lines
    all appeared, in the right order, at the END of the file once it exited. It
    cost a false alarm during a live deploy.

    Line buffering is the fix rather than `flush=True` at each call site (there are
    hundreds, and the next one added would silently reintroduce this) or
    `PYTHONUNBUFFERED` in the session env (which would have to be repeated at every
    spawn site, in two shells, and would not help a human piping the fleet update script by
    hand). A tty is already line-buffered, so this changes nothing interactively.

    Idempotent; call once near process start (the CLI entry does).
    """
    target_streams = (sys.stdout, sys.stderr) if streams is None else streams
    for stream in target_streams:
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            # A stream replaced by something without line_buffering support (pytest's
            # capture, a redirect_stdout StringIO) raises; buffering is a nicety, so
            # never let it take down the command.
            with contextlib.suppress(ValueError, OSError, TypeError):
                reconfigure(line_buffering=True)


def primary_disk_path(*, macos: bool | None = None) -> str:
    """The most meaningful filesystem path for this host's disk-usage sampling.

    macOS: the data volume (not the sealed system volume). Any other host: the
    root filesystem.
    """
    on_macos = is_macos() if macos is None else macos
    if on_macos:
        return "/System/Volumes/Data"
    return "/"
