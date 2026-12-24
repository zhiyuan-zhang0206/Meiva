"""launchd implementation of the `ProcessSupervisor` port and launchd process probes."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from base.host.system.launchd import write_launchd_plist
from base.native_process.stop_timing import STOP_UNIT_GRACE_S
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ProcessSupervisor,
    ServiceRef,
    ServiceState,
    UnitSpec,
)

from .contracts import Monotonic, Sleep, SubprocessRunner, UrlProbe

_log = logging.getLogger(__name__)
_DEFAULT_POLL_S: Final[float] = 0.25
# launchd kills a job's process at the unit's `ExitTimeOut`, `STOP_UNIT_GRACE_S` after it asked it to
# end. The same time again is for launchd to do so and to let go of the job. Only a process that not
# even SIGKILL ends is still there then.
_EXIT_TIMEOUT_S: Final[float] = 2 * STOP_UNIT_GRACE_S
# What launchctl exits with: it could not find the service; EINPROGRESS.
_NO_SUCH_SERVICE: Final = 113
_IN_PROGRESS: Final = 36
_PID_RE: Final[re.Pattern[str]] = re.compile(r"^\s*pid\s*=\s*(\d+)\b", re.MULTILINE)
_LISTENS_RE: Final[re.Pattern[str]] = re.compile(r"^n(?:127\.0\.0\.1|\*):(\d+)$", re.MULTILINE)
_NOT_RUNNING_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*state\s*=\s*not running(?:\s|$)", re.MULTILINE
)


def parse_launchctl_pid(output: str) -> int | None:
    if _NOT_RUNNING_RE.search(output):
        return None
    match = _PID_RE.search(output)
    if match is None:
        return None
    pid = int(match.group(1))
    return pid if pid > 0 else None


def _domain(service: ServiceRef) -> str:
    return f"gui/{service.uid}"


def _target(service: ServiceRef) -> str:
    return f"{_domain(service)}/{service.label}"


@dataclass(frozen=True, slots=True)
class LaunchdSupervisor:
    """Subprocess-backed `ProcessSupervisor` for launchd's `gui/<uid>/<label>` jobs."""

    run_subprocess: SubprocessRunner
    sleep: Sleep
    monotonic: Monotonic

    def start(
        self,
        service: ServiceRef,
        *,
        unit_path: Path | None = None,
    ) -> None:
        self._graceful_restart(
            service,
            unit_path=unit_path,
            graceful_timeout_s=0.0,
            restart_running=False,
        )

    def stop(self, service: ServiceRef) -> None:
        _ = self._unload(service)

    def _unload(self, service: ServiceRef) -> int | None:
        """Boot the job out and wait until launchd has no such job and its process is gone.

        The exit status of `bootout` does not settle it: launchctl gives up with EINPROGRESS on a
        process that takes a while to end, and launchd goes on. A job still there at the deadline is
        the failure.
        """
        target = _target(service)
        code, output = self.run_subprocess(["launchctl", "print", target], None)
        if code == _NO_SUCH_SERVICE:
            return None
        if code != 0:
            raise RuntimeError(f"launchctl print failed for {target}: {output.strip()}")
        pid = parse_launchctl_pid(output)
        code, output = self.run_subprocess(["launchctl", "bootout", target], None)
        said = "" if code == 0 else f": {output.strip()}"
        deadline = self.monotonic() + _EXIT_TIMEOUT_S
        while self._remains(target, pid):
            if code not in (0, _IN_PROGRESS):
                raise RuntimeError(f"launchctl bootout failed for {target}{said}")
            if self.monotonic() >= deadline:
                raise TimeoutError(f"{target} (pid={pid}) still runs after bootout{said}")
            self.sleep(_DEFAULT_POLL_S)
        return pid

    def _remains(self, target: str, pid: int | None) -> bool:
        if pid is not None and self.run_subprocess(["kill", "-0", str(pid)], None)[0] == 0:
            return True
        return self.run_subprocess(["launchctl", "print", target], None)[0] != _NO_SUCH_SERVICE

    def restart(
        self,
        service: ServiceRef,
        *,
        timeout_s: float,
        unit_path: Path | None = None,
    ) -> None:
        self._graceful_restart(
            service,
            unit_path=unit_path,
            graceful_timeout_s=timeout_s,
            restart_running=True,
        )

    def reload(self, unit: UnitSpec) -> int | None:
        """Unload the job, write its definition, and bootstrap it again.

        launchd keeps a job's arguments and environment from load time, and a signal restart
        respawns that cached job; only a bootout and bootstrap makes it run what the plist file
        now says. Return the original PID, if any, so callers can verify its replacement.
        """
        domain, target = _domain(unit.service), _target(unit.service)
        old_pid = self._unload(unit.service)
        write_launchd_plist(unit.path, unit.content, mode=unit.mode)
        output = ""
        for attempt in range(10):
            code, output = self.run_subprocess(
                ["launchctl", "bootstrap", domain, str(unit.path)], None
            )
            if code == 0:
                break
            if attempt < 9:
                self.sleep(1.0)
        else:
            raise RuntimeError(f"launchctl bootstrap failed for {target}: {output.strip()}")
        _ = self.run_subprocess(["launchctl", "kickstart", target], None)
        return old_pid

    def status(self, service: ServiceRef) -> ProcessStatus:
        code, output = self.run_subprocess(["launchctl", "print", _target(service)], None)
        if code == _NO_SUCH_SERVICE:
            return ProcessStatus(ServiceState.NOT_LOADED)
        if code != 0:
            return ProcessStatus(ServiceState.UNKNOWN)
        if _NOT_RUNNING_RE.search(output):
            return ProcessStatus(ServiceState.STOPPED)
        pid = parse_launchctl_pid(output)
        if pid is None:
            return ProcessStatus(ServiceState.UNKNOWN)
        return ProcessStatus(ServiceState.RUNNING, pid)

    def remove(self, service: ServiceRef, *, unit_path: Path | None = None) -> None:
        if unit_path is not None:
            unit_path.unlink(missing_ok=True)
        _ = self.run_subprocess(["launchctl", "bootout", _target(service)], None)

    def _query_pid(self, service: ServiceRef) -> int | None:
        code, output = self.run_subprocess(["launchctl", "print", _target(service)], None)
        if code != 0:
            return None
        return parse_launchctl_pid(output)

    def _graceful_restart(
        self,
        service: ServiceRef,
        *,
        unit_path: Path | None,
        graceful_timeout_s: float,
        restart_running: bool,
    ) -> None:
        target = _target(service)
        code, output = self.run_subprocess(["launchctl", "print", target], None)
        if code != 0 and unit_path is not None:
            self._bootstrap_job(target, unit_path)
            return
        old_pid = parse_launchctl_pid(output) if code == 0 else None
        if old_pid is None:
            self._run_kickstart(target, kill=False)
            return
        if not restart_running:
            return
        kill_code, kill_output = self.run_subprocess(["launchctl", "kill", "SIGTERM", target], None)
        if kill_code != 0:
            _log.warning(
                "launchctl kill SIGTERM failed for %s (exit=%d): %s",
                target,
                kill_code,
                kill_output.strip(),
            )
        outcome = self._await_service_exit(
            service,
            old_pid,
            graceful_timeout_s=graceful_timeout_s,
        )
        if outcome == "restarted":
            return
        self._run_kickstart(target, kill=outcome == "kickstart_kill")

    def _await_service_exit(
        self,
        service: ServiceRef,
        old_pid: int,
        *,
        graceful_timeout_s: float,
    ) -> Literal["restarted", "kickstart", "kickstart_kill"]:
        deadline = self.monotonic() + max(0.0, graceful_timeout_s)
        while True:
            current_pid = self._query_pid(service)
            if current_pid is None:
                return "kickstart"
            if current_pid != old_pid:
                return "restarted"
            if self.monotonic() >= deadline:
                _log.warning(
                    "Service %s (pid=%d) did not exit within %.1fs after SIGTERM; "
                    "falling back to launchctl kickstart -k",
                    _target(service),
                    old_pid,
                    graceful_timeout_s,
                )
                return "kickstart_kill"
            self.sleep(_DEFAULT_POLL_S)

    def _bootstrap_job(self, target: str, plist_path: Path) -> None:
        domain = target.rsplit("/", 1)[0]
        code, output = self.run_subprocess(
            ["launchctl", "bootstrap", domain, str(plist_path)], None
        )
        if code != 0:
            raise RuntimeError(f"launchctl bootstrap failed for {target}: {output.strip()}")

    def _run_kickstart(self, target: str, *, kill: bool) -> None:
        cmd = (
            ["launchctl", "kickstart", "-k", target] if kill else ["launchctl", "kickstart", target]
        )
        code, output = self.run_subprocess(cmd, None)
        if code != 0:
            raise RuntimeError(f"launchctl kickstart failed for {target}: {output.strip()}")


def process_release(pid: int, releases_dir: Path, run_subprocess: SubprocessRunner) -> str | None:
    """The release a process of a service runs from; None before its launch script has chosen one.

    The Host and the sidecars are started with their release's interpreter; Next.js renames its
    process and works in its release's web tree.
    """
    _, command = run_subprocess(["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)], None)
    _, cwd = run_subprocess(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], None
    )
    prefix = re.escape(str(releases_dir.resolve()))
    match = re.search(rf"{prefix}/([^/\s]+)/", f"{command}\n{cwd}")
    return None if match is None else match.group(1)


def loopback_ports(pid: int, run_subprocess: SubprocessRunner) -> tuple[int, ...]:
    """The TCP ports on which a process answers this computer."""
    _, output = run_subprocess(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], None
    )
    return tuple(dict.fromkeys(int(one.group(1)) for one in _LISTENS_RE.finditer(output)))


def web_serves_release(
    service: ServiceRef,
    *,
    supervisor: ProcessSupervisor,
    port: int,
    release: Path,
    run_subprocess: SubprocessRunner,
    probe_url: UrlProbe,
) -> bool:
    """Require the supervised job to own the local listener and run from the release."""
    pid = supervisor.status(service).pid
    return (
        pid is not None
        and process_release(pid, release.parent, run_subprocess) == release.name
        and port in loopback_ports(pid, run_subprocess)
        and probe_url(f"http://127.0.0.1:{port}/login", 2.0)
    )
