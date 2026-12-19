from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Final, Literal

from .contracts import Monotonic, Sleep, SubprocessRunner, UrlProbe, validate_node_name
from .fs_ops import read_deploy_status
from .plist import DEPLOY_PLIST_PREFIX

_log = logging.getLogger(__name__)
_DEFAULT_SIGTERM_TIMEOUT_S: Final[float] = 30.0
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


def query_launchctl_pid(target: str, run_subprocess: SubprocessRunner) -> int | None:
    code, output = run_subprocess(["launchctl", "print", target], None)
    if code != 0:
        return None
    return parse_launchctl_pid(output)


def is_launchd_service_running(target: str, *, run_subprocess: SubprocessRunner) -> bool:
    return query_launchctl_pid(target, run_subprocess) is not None


def web_serves_release(
    target: str, *, port: int, release: Path, run_subprocess: SubprocessRunner, probe_url: UrlProbe
) -> bool:
    """Require the launchd job to own the local listener and run in the release's web tree."""
    pid = query_launchctl_pid(target, run_subprocess)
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
    target: str, *, release: Path, old_pid: int | None, run_subprocess: SubprocessRunner
) -> int | None:
    """Find a new launchd PID that has exec'd the bridge from the release's interpreter path."""
    pid = query_launchctl_pid(target, run_subprocess)
    if pid is None or pid == old_pid:
        return None
    code, output = run_subprocess(["/bin/ps", "-ww", "-p", str(pid), "-o", "command="], None)
    # Compare the full argv prefix without resolving the interpreter symlink. The Python binary
    # itself can be shared by several releases, but node_entry passes the release path in argv.
    command = f"{release.resolve() / '.venv/bin/python'} -m services.external_bridge "
    if code == 0 and output.lstrip().startswith(command):
        return pid
    return None


def bridge_pid_matches(
    target: str, expected_pid: int, *, run_subprocess: SubprocessRunner
) -> bool | None:
    """Sample the loaded process after its release has been checked. None means unavailable."""
    try:
        code, output = run_subprocess(["launchctl", "print", target], None)
    except OSError:
        return None
    if code == 113:  # launchctl could not find the service.
        return False
    if code != 0:
        return None
    if _NOT_RUNNING_RE.search(output):
        return False
    pid = parse_launchctl_pid(output)
    return None if pid is None else pid == expected_pid


def _run_kickstart(target: str, run_subprocess: SubprocessRunner, *, kill: bool) -> None:
    cmd = ["launchctl", "kickstart", "-k", target] if kill else ["launchctl", "kickstart", target]
    code, output = run_subprocess(cmd, None)
    if code != 0:
        raise RuntimeError(f"launchctl kickstart failed for {target}: {output.strip()}")


PhaseScope = Callable[[str], AbstractContextManager[object]]


def _no_phase(_name: str) -> AbstractContextManager[object]:
    return nullcontext()


def _await_service_exit(
    target: str,
    old_pid: int,
    *,
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
    graceful_timeout_s: float,
    poll_s: float,
) -> Literal["restarted", "kickstart", "kickstart_kill"]:
    deadline = monotonic() + max(0.0, graceful_timeout_s)
    while True:
        current_pid = query_launchctl_pid(target, run_subprocess)
        if current_pid is None:
            return "kickstart"
        if current_pid != old_pid:
            return "restarted"
        if monotonic() >= deadline:
            _log.warning(
                "Service %s (pid=%d) did not exit within %.1fs after SIGTERM; "
                "falling back to launchctl kickstart -k",
                target,
                old_pid,
                graceful_timeout_s,
            )
            return "kickstart_kill"
        sleep(poll_s)


def graceful_restart_launchd_service(
    target: str,
    *,
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
    graceful_timeout_s: float = _DEFAULT_SIGTERM_TIMEOUT_S,
    poll_s: float = _DEFAULT_POLL_S,
    phase: PhaseScope = _no_phase,
    unloaded_plist: Path | None = None,
    restart_running: bool = True,
) -> None:
    """Start an unloaded service and optionally restart one that is already running.

    ``phase("bootout")`` brackets the stop-and-wait, ``phase("bootstrap")`` the kickstart.
    """
    code, output = run_subprocess(["launchctl", "print", target], None)
    if code != 0 and unloaded_plist is not None:
        with phase("bootstrap"):
            _bootstrap_launchd_job(target, unloaded_plist, run_subprocess)
        return
    old_pid = parse_launchctl_pid(output) if code == 0 else None
    if old_pid is None:
        with phase("bootstrap"):
            _run_kickstart(target, run_subprocess, kill=False)
        return
    if not restart_running:
        return

    with phase("bootout"):
        kill_code, kill_output = run_subprocess(["launchctl", "kill", "SIGTERM", target], None)
        if kill_code != 0:
            _log.warning(
                "launchctl kill SIGTERM failed for %s (exit=%d): %s",
                target,
                kill_code,
                kill_output.strip(),
            )
        outcome = _await_service_exit(
            target,
            old_pid,
            run_subprocess=run_subprocess,
            sleep=sleep,
            monotonic=monotonic,
            graceful_timeout_s=graceful_timeout_s,
            poll_s=poll_s,
        )
    if outcome == "restarted":
        return
    with phase("bootstrap"):
        _run_kickstart(target, run_subprocess, kill=outcome == "kickstart_kill")


def bootstrap_launchd_agent(
    *,
    uid: int,
    label: str,
    plist_path: Path,
    run_subprocess: SubprocessRunner,
    xpc_service_name: str | None = None,
) -> None:
    domain = f"gui/{uid}"
    target = f"{domain}/{label}"
    if xpc_service_name != label:
        _ = run_subprocess(["launchctl", "bootout", target], None)
    _bootstrap_launchd_job(target, plist_path, run_subprocess)


def _bootstrap_launchd_job(target: str, plist_path: Path, run_subprocess: SubprocessRunner) -> None:
    domain = target.rsplit("/", 1)[0]
    code, output = run_subprocess(["launchctl", "bootstrap", domain, str(plist_path)], None)
    if code != 0:
        raise RuntimeError(f"launchctl bootstrap failed for {target}: {output.strip()}")


def reload_launchd_agent(
    *,
    uid: int,
    label: str,
    plist_path: Path,
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
    exit_timeout_s: float = 60.0,
    phase: PhaseScope = _no_phase,
) -> int | None:
    """Boot the job out, wait for its process to exit, and bootstrap it again from `plist_path`.

    launchd keeps a job's arguments and environment from load time, and a signal restart respawns
    that cached job; only a bootout and bootstrap makes it run what the plist file now says.
    Return the original PID, if any, so callers can verify its replacement.
    """
    domain = f"gui/{uid}"
    target = f"{domain}/{label}"
    with phase("bootout"):
        old_pid = query_launchctl_pid(target, run_subprocess)
        _ = run_subprocess(["launchctl", "bootout", target], None)
        deadline = monotonic() + max(0.0, exit_timeout_s)
        while old_pid is not None and run_subprocess(["kill", "-0", str(old_pid)], None)[0] == 0:
            if monotonic() >= deadline:
                raise TimeoutError(f"{target} (pid={old_pid}) still runs after bootout")
            sleep(_DEFAULT_POLL_S)
    with phase("bootstrap"):
        output = ""
        for attempt in range(10):
            code, output = run_subprocess(["launchctl", "bootstrap", domain, str(plist_path)], None)
            if code == 0:
                break
            if attempt < 9:
                sleep(1.0)
        else:
            raise RuntimeError(f"launchctl bootstrap failed for {target}: {output.strip()}")
        _ = run_subprocess(["launchctl", "kickstart", target], None)
    return old_pid


def bootout_launchd_agent(
    *,
    uid: int,
    label: str,
    run_subprocess: SubprocessRunner,
) -> tuple[int, str]:
    return run_subprocess(["launchctl", "bootout", f"gui/{uid}/{label}"], None)


def stop_launchd_agent(
    target: str,
    *,
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
    timeout_s: float,
) -> None:
    """Unload the job and wait for its original process to exit."""
    code, output = run_subprocess(["launchctl", "print", target], None)
    if code == 113:  # launchctl could not find the service.
        return
    if code != 0:
        raise RuntimeError(f"launchctl print failed for {target}: {output.strip()}")
    pid = parse_launchctl_pid(output)
    code, output = run_subprocess(["launchctl", "bootout", target], None)
    if code != 0:
        raise RuntimeError(f"launchctl bootout failed for {target}: {output.strip()}")
    deadline = monotonic() + timeout_s
    while pid is not None and run_subprocess(["kill", "-0", str(pid)], None)[0] == 0:
        if monotonic() >= deadline:
            raise TimeoutError(f"{target} (PID {pid}) did not exit after bootout")
        sleep(_DEFAULT_POLL_S)


def reap_stale_deploy_plists(
    *,
    host_home: Path,
    user_home: Path,
    node: str,
    uid: int,
    run_subprocess: SubprocessRunner,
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
        target = f"gui/{uid}/{label}"
        pid = query_launchctl_pid(target, run_subprocess)
        # Never kill an updater that is actively running right now.
        if pid is not None and status_val in {"scheduled", "activating"}:
            continue
        # An updater that already reported "active" may still be pruning old releases.
        if pid is not None and status_doc is not None and status_doc.get("prune_pending") is True:
            continue
        if pid is None or status_val in {"active", "rolled_back", "failed", "rolled_back_manual"}:
            _ = bootout_launchd_agent(uid=uid, label=label, run_subprocess=run_subprocess)
            plist_path.unlink(missing_ok=True)
            reaped.append(label)
    return tuple(reaped)
