"""Host-platform facts and POSIX process primitives below the import graph.

Platform predicates query Python's current platform without import-time probes.
"""

from __future__ import annotations

import contextlib
import os
import platform
import re
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable, Mapping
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


# meiva:note
# The label is one key of the process environment, and a caller that was handed an environment
# (`Host.environ` where it holds a host) must be answered from that one: a reader reaching for the
# live `os.environ` cannot be told a different answer, which is what made every caller of this an
# ambient acquisition.
def launchd_job_label(environ: Mapping[str, str]) -> str | None:
    """The launchd label naming this process, or None outside a LaunchAgent.

    launchd sets ``XPC_SERVICE_NAME`` only for the job's DIRECT child — the job
    process itself. Every exec'd descendant reads ``"0"`` on current macOS
    (2026-09-17, three LaunchAgent shapes incl. the bash -> python chain a
    converge runs under), so this is a hint, not proof of ownership:
    destructive converges must confirm against the live process tree with
    :func:`descends_from_launchd_job`. Per-process scheduler identity, not
    operator-configurable Meiva settings.
    """
    return environ.get("XPC_SERVICE_NAME")


def _launchd_print(
    label: str,
    *,
    uid: int,
    macos: bool | None = None,
) -> subprocess.CompletedProcess[str] | None:
    on_macos = is_macos() if macos is None else macos
    if not on_macos:
        return None
    return subprocess.run(  # noqa: S603
        ["launchctl", "print", f"gui/{uid}/{label}"],
        capture_output=True,
        text=True,
        check=False,
    )


# meiva:note
# Resolve an optional PID to the current process ID when None.
def resolve_pid(pid: int | None) -> int:
    return os.getpid() if pid is None else pid


def descends_from_launchd_job(
    label: str,
    *,
    uid: int,
    macos: bool | None = None,
    current_pid: int | None = None,
    launchctl_print: tuple[int, str] | None = None,
    parent_pids: Mapping[int, int | None] | None = None,
) -> bool:
    """True when this process runs inside the live process tree of launchd job ``label``.

    The ownership boundary behind the self-reload guards (``base/host/system/cron``,
    ``base/os_watchdog_probe``): ``launchctl bootout`` terminates the job's
    whole process tree, so a converge running beneath the job it is about to
    replace would kill its own recovery. The inherited ``XPC_SERVICE_NAME``
    cannot prove ownership — only the job's direct child reads the label
    while descendants read ``"0"`` (docs/postmortems/0008) — so ask the scheduler
    for the job's current pid and walk this process's ancestry instead.

    False off macOS, when the job is not loaded/not running (it owns no live
    process then), and whenever an ancestor cannot be read: callers proceed
    with a replacement unless ownership is PROVEN.
    """
    on_macos = is_macos() if macos is None else macos
    if not on_macos:
        return False
    if launchctl_print is not None:
        returncode, stdout = launchctl_print
    else:
        result = _launchd_print(label, uid=uid, macos=on_macos)
        if result is None:
            return False
        returncode, stdout = result.returncode, result.stdout
    if returncode != 0:
        return False
    match = re.search(r"(?m)^\s*pid = (\d+)\s*$", stdout)
    if match is None:
        return False  # loaded but not running — it owns no live process
    job_pid = int(match.group(1))
    pid = resolve_pid(current_pid)
    while pid > 1:  # bounded by reaching launchd (pid 1)
        if pid == job_pid:
            return True
        parent = parent_pids.get(pid) if parent_pids is not None else _parent_pid(pid)
        if parent is None or parent == pid:
            return False
        pid = parent
    return False


def _parent_pid(pid: int) -> int | None:
    """The parent pid of ``pid``, or None when ps cannot answer."""
    result = subprocess.run(  # noqa: S603
        ["ps", "-o", "ppid=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    value = result.stdout.strip()
    if result.returncode != 0 or not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def raise_fd_limit(desired: int) -> None:
    """Raise this process's soft RLIMIT_NOFILE toward `desired` (best-effort).

    A process launched from launchd can inherit a low (256) fd ceiling.
    """
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    ceiling = desired if hard == resource.RLIM_INFINITY else min(desired, hard)
    if soft < ceiling:
        resource.setrlimit(resource.RLIMIT_NOFILE, (ceiling, hard))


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


# meiva:note
# The lock is one file per account, outside every home: a per-home lock would not serialize two
# clusters sharing one crontab. Which account is a value the converge entry already read
# (`UserSession.user_home`, carried in `JobRoots`), so the caller hands it in rather than this
# function asking the process for its own home.
@contextlib.contextmanager
def crontab_lock(*, user_home: Path) -> Generator[None]:
    """Serialize read-modify-write cycles over the user's crontab.

    `crontab -l` → filter → `crontab -` is three steps with no atomicity:
    two co-located clusters (or a gateway restart racing a converge) both
    read the old crontab, and the second writer overwrites the first's
    just-added line — for the watchdog-probe that line is the last line of
    supervision, and losing it silently leaves agent-host/ops/browser
    sessions down with nobody watching (audit 2026-08-08 P1).

    The lock file lives OUTSIDE $MEIVA_HOME (a per-home lock would not
    serialize across clusters sharing one crontab) but inside the user's
    home, so a /tmp sweep cannot unlink it mid-hold. It is advisory —
    every crontab rewrite in the repo must go through this lock.
    """
    with file_lock(user_home / ".meiva-crontab.lock"):
        yield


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
