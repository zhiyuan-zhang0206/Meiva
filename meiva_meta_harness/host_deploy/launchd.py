"""launchd implementation of the `ProcessSupervisor` port and launchd process probes."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from stat import S_IMODE
from typing import Final, Literal, assert_never

from meiva_meta_harness.entrypoints.node_entry import ISOLATED_MODULE_FLAGS
from meiva_meta_harness.host.system.process_supervisor import (
    PhaseScope,
    ProcessStatus,
    ProcessSupervisor,
    ServiceRef,
    ServiceState,
    UnitSpec,
    no_phase,
)

from .contracts import Monotonic, Sleep, SubprocessRunner, UrlProbe, validate_node_name
from .fs_ops import read_deploy_status, write_bytes_atomic
from .plist import DEPLOY_PLIST_PREFIX

_log = logging.getLogger(__name__)
_DEFAULT_POLL_S: Final[float] = 0.25
_PID_RE: Final[re.Pattern[str]] = re.compile(r"^\s*pid\s*=\s*(\d+)\b", re.MULTILINE)
_NOT_RUNNING_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*state\s*=\s*not running(?:\s|$)", re.MULTILINE
)
_ARGUMENTS_RE: Final[re.Pattern[str]] = re.compile(
    r"^\targuments = \{\n(.*?)^\t\}$", re.MULTILINE | re.DOTALL
)

LAUNCHD_SIGTERM_RESTART_SH: Final[str] = """\
_launchctl_pid() {
  local svc="$1" out=""
  if ! out="$(launchctl print "$svc" 2>/dev/null)"; then
    return 0
  fi
  printf '%s\\n' "$out" | awk '
    /^[[:space:]]*state[[:space:]]*=[[:space:]]*not running([[:space:]]|$)/ { not_running = 1 }
    !found && /^[[:space:]]*pid[[:space:]]*=[[:space:]]*[0-9]+/ {
      val = $0
      sub(/^[[:space:]]*pid[[:space:]]*=[[:space:]]*/, "", val)
      sub(/[^0-9].*/, "", val)
      if (val + 0 > 0) { pid = val; found = 1 }
    }
    END { if (!not_running && found) print pid }
  '
}
graceful_restart_service() {
  local svc="$1" graceful_timeout_s="${2:-30}"
  local old_pid="" cur_pid="" restart_deadline=0
  old_pid="$(_launchctl_pid "$svc")"
  if [ -z "$old_pid" ]; then
    launchctl kickstart "$svc"
    return $?
  fi
  launchctl kill SIGTERM "$svc" || true
  restart_deadline=$(( $(date +%s) + graceful_timeout_s ))
  while :; do
    cur_pid="$(_launchctl_pid "$svc")"
    if [ -z "$cur_pid" ]; then
      launchctl kickstart "$svc"
      return $?
    fi
    if [ "$cur_pid" != "$old_pid" ]; then
      return 0
    fi
    if [ "$(date +%s)" -ge "$restart_deadline" ]; then
      echo "WARNING: $svc (pid=$old_pid) did not exit within ${graceful_timeout_s}s after SIGTERM; falling back to launchctl kickstart -k" >&2
      launchctl kickstart -k "$svc"
      return $?
    fi
    sleep 0.25
  done
}"""


def parse_launchctl_arguments(output: str) -> tuple[str, ...] | None:
    """The arguments launchd loaded for a job, read from `launchctl print`; None without them.

    launchd keeps these from the moment it loaded the job, so they differ from its plist file when
    the file changed without a `bootout` and `bootstrap`.
    """
    match = _ARGUMENTS_RE.search(output)
    if match is None:
        return None
    return tuple(line.removeprefix("\t\t") for line in match.group(1).splitlines())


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


def _unit_is_current(unit: UnitSpec) -> bool:
    try:
        return (
            unit.path.is_file()
            and not unit.path.is_symlink()
            and S_IMODE(unit.path.stat().st_mode) == (unit.mode & 0o777)
            and unit.path.read_bytes() == unit.content
        )
    except OSError:
        return False


@dataclass(frozen=True, slots=True)
class LaunchdSupervisor:
    """Subprocess-backed `ProcessSupervisor` for launchd's `gui/<uid>/<label>` jobs."""

    run_subprocess: SubprocessRunner
    sleep: Sleep
    monotonic: Monotonic

    def install(
        self,
        unit: UnitSpec,
        *,
        start: bool = False,
        replace_loaded: bool = True,
    ) -> None:
        if not _unit_is_current(unit):
            write_bytes_atomic(unit.path, unit.content, mode=unit.mode)
        if not start:
            return
        target = _target(unit.service)
        if replace_loaded:
            _ = self.run_subprocess(["launchctl", "bootout", target], None)
        self._bootstrap_job(target, unit.path)

    def start(
        self,
        service: ServiceRef,
        *,
        unit_path: Path | None = None,
        phase: PhaseScope = no_phase,
    ) -> None:
        self._graceful_restart(
            service,
            unit_path=unit_path,
            graceful_timeout_s=0.0,
            phase=phase,
            restart_running=False,
        )

    def stop(self, service: ServiceRef, *, timeout_s: float) -> None:
        target = _target(service)
        code, output = self.run_subprocess(["launchctl", "print", target], None)
        if code == 113:  # launchctl could not find the service.
            return
        if code != 0:
            raise RuntimeError(f"launchctl print failed for {target}: {output.strip()}")
        pid = parse_launchctl_pid(output)
        code, output = self.run_subprocess(["launchctl", "bootout", target], None)
        if code != 0:
            raise RuntimeError(f"launchctl bootout failed for {target}: {output.strip()}")
        deadline = self.monotonic() + timeout_s
        while pid is not None and self.run_subprocess(["kill", "-0", str(pid)], None)[0] == 0:
            if self.monotonic() >= deadline:
                raise TimeoutError(f"{target} (PID {pid}) did not exit after bootout")
            self.sleep(_DEFAULT_POLL_S)

    def restart(
        self,
        service: ServiceRef,
        *,
        timeout_s: float,
        unit_path: Path | None = None,
        phase: PhaseScope = no_phase,
    ) -> None:
        self._graceful_restart(
            service,
            unit_path=unit_path,
            graceful_timeout_s=timeout_s,
            phase=phase,
            restart_running=True,
        )

    def reload(
        self,
        service: ServiceRef,
        *,
        unit_path: Path,
        timeout_s: float,
        phase: PhaseScope = no_phase,
    ) -> int | None:
        """Boot the job out, wait for its process to exit, and bootstrap it again from `unit_path`.

        launchd keeps a job's arguments and environment from load time, and a signal restart
        respawns that cached job; only a bootout and bootstrap makes it run what the plist file
        now says. Return the original PID, if any, so callers can verify its replacement.
        """
        domain = _domain(service)
        target = _target(service)
        with phase("bootout"):
            old_pid = self._query_pid(service)
            _ = self.run_subprocess(["launchctl", "bootout", target], None)
            deadline = self.monotonic() + max(0.0, timeout_s)
            while (
                old_pid is not None
                and self.run_subprocess(["kill", "-0", str(old_pid)], None)[0] == 0
            ):
                if self.monotonic() >= deadline:
                    raise TimeoutError(f"{target} (pid={old_pid}) still runs after bootout")
                self.sleep(_DEFAULT_POLL_S)
        with phase("bootstrap"):
            output = ""
            for attempt in range(10):
                code, output = self.run_subprocess(
                    ["launchctl", "bootstrap", domain, str(unit_path)], None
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
        if code == 113:  # launchctl could not find the service.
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
        phase: PhaseScope,
        restart_running: bool,
    ) -> None:
        target = _target(service)
        code, output = self.run_subprocess(["launchctl", "print", target], None)
        if code != 0 and unit_path is not None:
            with phase("bootstrap"):
                self._bootstrap_job(target, unit_path)
            return
        old_pid = parse_launchctl_pid(output) if code == 0 else None
        if old_pid is None:
            with phase("bootstrap"):
                self._run_kickstart(target, kill=False)
            return
        if not restart_running:
            return
        with phase("bootout"):
            kill_code, kill_output = self.run_subprocess(
                ["launchctl", "kill", "SIGTERM", target], None
            )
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
        with phase("bootstrap"):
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


def web_serves_release(
    service: ServiceRef,
    *,
    supervisor: ProcessSupervisor,
    port: int,
    release: Path,
    run_subprocess: SubprocessRunner,
    probe_url: UrlProbe,
) -> bool:
    """Require the supervised job to own the local listener and run in the release's web tree."""
    pid = supervisor.status(service).pid
    if pid is None:
        return False
    lsof = ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid)]
    code, output = run_subprocess([*lsof, "-d", "cwd", "-Fn"], None)
    expected_cwd = (release / "ui" / "web").resolve()
    if code != 0 or f"n{expected_cwd}" not in output.splitlines():
        return False
    code, output = run_subprocess([*lsof, f"-iTCP:{port}", "-sTCP:LISTEN", "-Fn"], None)
    binds = {f"n127.0.0.1:{port}", f"n*:{port}"}
    return (
        code == 0
        and bool(binds.intersection(output.splitlines()))
        and probe_url(f"http://127.0.0.1:{port}/login", 2.0)
    )


def bridge_release_pid(
    service: ServiceRef,
    *,
    supervisor: ProcessSupervisor,
    release: Path,
    old_pid: int | None,
    run_subprocess: SubprocessRunner,
) -> int | None:
    """Find a new supervised PID that has exec'd the bridge from the release's interpreter path."""
    pid = supervisor.status(service).pid
    if pid is None or pid == old_pid:
        return None
    code, output = run_subprocess(["/bin/ps", "-ww", "-p", str(pid), "-o", "command="], None)
    # Compare the full argv prefix without resolving the interpreter symlink. The Python binary
    # itself can be shared by several releases, but node_entry passes the release path in argv.
    flags = " ".join(ISOLATED_MODULE_FLAGS)
    command = (
        f"{release.resolve() / '.venv/bin/python'} {flags} meiva_meta_harness.external_bridge "
    )
    if code == 0 and output.lstrip().startswith(command):
        return pid
    return None


def bridge_pid_matches(
    service: ServiceRef,
    expected_pid: int,
    *,
    supervisor: ProcessSupervisor,
) -> bool | None:
    """Sample the loaded process after its release has been checked. None means unavailable."""
    try:
        status = supervisor.status(service)
    except OSError:
        return None
    match status.state:
        case ServiceState.RUNNING:
            return status.pid == expected_pid
        case ServiceState.STOPPED | ServiceState.NOT_LOADED:
            return False
        case ServiceState.UNKNOWN:
            return None
        case _:
            assert_never(status.state)


def reap_stale_deploy_plists(
    *,
    host_home: Path,
    user_home: Path,
    node: str,
    uid: int,
    supervisor: ProcessSupervisor,
    launch_agents_dir: Path | None = None,
) -> tuple[str, ...]:
    """Remove leftover transient deploy plists whose launchd jobs are no longer running."""
    validated_node = validate_node_name(node)
    agents_dir = (
        user_home.resolve() / "Library" / "LaunchAgents"
        if launch_agents_dir is None
        else launch_agents_dir.resolve()
    )
    if not agents_dir.is_dir():
        return ()
    prefix = f"{DEPLOY_PLIST_PREFIX}{validated_node}."
    reaped: list[str] = []
    for plist_path in sorted(agents_dir.glob(f"{prefix}*.plist")):
        label = plist_path.stem
        release_id = label.removeprefix(prefix)
        status_doc = read_deploy_status(host_home / "state" / "deploy-runs" / f"{release_id}.json")
        status_val = status_doc.get("status") if status_doc is not None else None
        service = ServiceRef(label, uid)
        pid = supervisor.status(service).pid
        # Never kill an updater that is actively running right now.
        if pid is not None and status_val in {"scheduled", "activating"}:
            continue
        # An updater that already reported "active" may still be pruning old releases.
        if pid is not None and status_doc is not None and status_doc.get("prune_pending") is True:
            continue
        if pid is None or status_val in {"active", "failed"}:
            supervisor.remove(service, unit_path=plist_path)
            reaped.append(label)
    return tuple(reaped)
