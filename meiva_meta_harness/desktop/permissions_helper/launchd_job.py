"""The launchd job surface of the macOS permissions helper.

One home for the per-cluster LaunchAgent identity — label, plist path, launchd
domain — and for bounded ``launchctl print`` inspection of the job. The
build/cert/repair steps stay in ``lifecycle``; that module delegates the job
identity here so the label formula exists once, and ``lifecycle`` reads the job
through ``helper_job_loaded``, which distinguishes absence from query errors. ``scripts/host_ops/tcc/helper-signing.py`` also reads the job and its
facts here.
``require_retired_helper`` admits replacing a stale installed artifact
only once that retirement is complete.

"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import psutil

from base.clock import Timers
from base.host.boundary.fields import optional_str_field
from base.host.system.hostport import Host
from base.host.system.launchd import LAUNCHD_PLIST_MODE

HELPER_BUNDLE_ID = "com.meiva.permissions-helper"
"""Fixed across clusters so one TCC grant covers all (the grant keys on this)."""

_READ_TIMEOUT_S = 30.0
"""Bound for one launchctl query — local IPC with launchd."""


class BoundedRunner(Protocol):
    def __call__(
        self,
        cmd: Sequence[str],
        /,
        *,
        timeout: float,
        capture_output: bool = ...,
    ) -> subprocess.CompletedProcess[bytes]: ...


# meiva:note
# What the helper's launchd job identity reads of the world, read once by the entry that runs the
# command: the real user id (the launchd domain is `gui/<uid>`), the platform system (`"darwin"`
# or `"linux"`; only macOS has a helper) and the OS account home (the LaunchAgents directory lives
# under it). The command runner and the timers are separate arguments, not fields: they are
# ports, not facts.
@dataclass(frozen=True, slots=True)
class LaunchdFacts:
    uid: int
    platform: str
    user_home: Path

    @classmethod
    def of(cls, host: Host, *, user_home: Path) -> LaunchdFacts:
        return cls(uid=host.uid, platform=host.platform.system, user_home=user_home)

    @property
    def domain(self) -> str:
        return helper_job_domain(self.uid)

    @property
    def agents_dir(self) -> Path:
        return helper_job_agents_dir(self.user_home)


def helper_job_label(home: Path) -> str:
    """This cluster's helper LaunchAgent label (``<bundle id>.<home slug>``).

    Per-cluster, keyed on the home-path slug (path-only identity); the bundle id
    (the TCC grant) stays shared across clusters.
    """
    from meiva_meta_harness.host.env.names import home_slug

    return f"{HELPER_BUNDLE_ID}.{home_slug(home)}"


# meiva:note
# The launchd domain this login session's jobs live in (`gui/<uid>`).
def helper_job_domain(uid: int) -> str:
    return f"gui/{uid}"


# meiva:note
# The directory the user's LaunchAgent plists live in.
def helper_job_agents_dir(user_home: Path) -> Path:
    return user_home / "Library" / "LaunchAgents"


def helper_job_plist_path(home: Path, *, facts: LaunchdFacts) -> Path:
    return facts.agents_dir / f"{helper_job_label(home)}.plist"


# meiva:note
# Repair mode bits, never contents: a definition this user owns that still carries a group/other
# write bit was installed before the writer set the mode explicitly (a 002 umask made it 0664), and
# the repair applies only to regular files owned by this user.
def repair_job_plist_mode(path: Path, *, uid: int, mode: int = LAUNCHD_PLIST_MODE) -> str | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or not info.st_mode & 0o022:
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fchmod(fd, mode)
    finally:
        os.close(fd)
    return (
        f"repaired the installed helper definition {path}: mode "
        f"{stat.S_IMODE(info.st_mode):04o} -> {mode:04o} "
        "(installed under a looser umask; contents untouched)"
    )


def helper_job_loaded(home: Path, *, facts: LaunchdFacts, run: BoundedRunner) -> bool:
    """Whether launchd holds this home's helper job; an unknown answer raises."""
    return inspect_helper_job(home, facts=facts, run=run) is not None


@dataclass(frozen=True, slots=True)
class LoadedHelper:
    pid: int | None


def inspect_helper_job(
    home: Path, *, facts: LaunchdFacts, run: BoundedRunner
) -> LoadedHelper | None:
    target = f"{facts.domain}/{helper_job_label(home)}"
    result = run(["launchctl", "print", target], timeout=_READ_TIMEOUT_S, capture_output=True)
    if result.returncode == 113 and b"Could not find service" in result.stderr:
        return None
    if result.returncode:
        raise RuntimeError(f"cannot inspect helper job {target}: {result.stderr!r}")
    match = re.search(rb"^\s*pid\s*=\s*([1-9]\d*)\s*$", result.stdout, re.MULTILINE)
    return LoadedHelper(int(match[1]) if match else None)


def require_retired_helper(
    executable: Path, *, home: Path, facts: LaunchdFacts, run: BoundedRunner
) -> None:
    """Refuse replacing this home's installed helper executable while it may still run.

    The installed artifact is replaced only after retirement: launchd holds no job under this home's label,
    the job's plist is gone, and no live process runs ``executable``. An unknown
    launchd answer raises from ``helper_job_loaded``; it never reads as absence.
    """
    plist = helper_job_plist_path(home, facts=facts)
    if helper_job_loaded(home, facts=facts, run=run):
        blocker = f"launchd still has {facts.domain}/{helper_job_label(home)} loaded"
    elif plist.exists() or plist.is_symlink():
        blocker = f"its job definition {plist} is still registered"
    elif pids := executable_pids(executable):
        blocker = f"pid {', '.join(map(str, pids))} still runs {executable}"
    else:
        return
    raise RuntimeError(
        f"the installed permissions helper is stale but still in use ({blocker}); "
        "stop and unregister this home's helper job from outside its process tree before replacing it"
    )


def executable_pids(executable: Path) -> list[int]:
    """Live processes whose image was loaded from the file at ``executable``.

    A process whose executable path the kernel does not report (another user's,
    a zombie's, or one whose image file was already unlinked) cannot be running
    the file now at that path, so replacing it cannot disturb that process.
    """
    target = executable.resolve()
    return sorted(
        process.pid
        for process in psutil.process_iter(["exe"])
        if (exe := optional_str_field(process.info, "exe")) and Path(exe).resolve() == target
    )


# launchd normally reaps its child on bootout. Allow one second for that exit before
# asking only a remaining, exact helper image to terminate, and four more to drain.
_TERMINATE_AFTER_S = 1.0
_EXIT_TIMEOUT_S = 5.0
_EXIT_POLL_S = 0.1


def _terminate_helper(pid: int, executable: Path, app_dir: Path) -> None:
    # Recheck the path on a PID-reuse-aware handle. Never follow a bundle symlink
    # to another executable, even if the scan found a process via that symlink.
    expected = app_dir.resolve() / executable.relative_to(app_dir)
    with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        process = psutil.Process(pid)
        if executable.resolve() == expected and Path(process.exe()).resolve() == expected:
            process.terminate()


def wait_for_helper_exit(
    executable: Path,
    *,
    app_dir: Path,
    timers: Timers,
    job: LoadedHelper | None,
    pids_for: Callable[[Path], list[int]] = executable_pids,
    terminate: Callable[[int, Path, Path], None] = _terminate_helper,
) -> None:
    started = timers.monotonic()
    pid = job.pid if job else None
    while pids := pids_for(executable):
        elapsed = timers.monotonic() - started
        if elapsed >= _EXIT_TIMEOUT_S:
            raise RuntimeError(f"helper still running at {executable}: {pids}")
        if elapsed >= _TERMINATE_AFTER_S and pid is not None and pid in pids:
            terminate(pid, executable, app_dir)
            pid = None
        timers.sleep(_EXIT_POLL_S)
