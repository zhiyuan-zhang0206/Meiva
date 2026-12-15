from __future__ import annotations

import logging
import re
from typing import Final

from .contracts import Monotonic, Sleep, SubprocessRunner

_log = logging.getLogger(__name__)
_DEFAULT_GRACEFUL_TIMEOUT_S: Final[float] = 30.0
_DEFAULT_POLL_S: Final[float] = 0.25
_PID_RE: Final[re.Pattern[str]] = re.compile(r"^\s*pid\s*=\s*(\d+)\b", re.MULTILINE)
_NOT_RUNNING_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*state\s*=\s*not running(?:\s|$)", re.MULTILINE
)

LAUNCHD_GRACEFUL_RESTART_SH: Final[str] = """\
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


def _run_kickstart(target: str, run_subprocess: SubprocessRunner, *, kill: bool) -> None:
    cmd = ["launchctl", "kickstart", "-k", target] if kill else ["launchctl", "kickstart", target]
    code, output = run_subprocess(cmd, None)
    if code != 0:
        raise RuntimeError(f"launchctl kickstart failed for {target}: {output.strip()}")


def graceful_restart_launchd_service(
    target: str,
    *,
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
    graceful_timeout_s: float = _DEFAULT_GRACEFUL_TIMEOUT_S,
    poll_s: float = _DEFAULT_POLL_S,
) -> None:
    old_pid = query_launchctl_pid(target, run_subprocess)
    if old_pid is None:
        _run_kickstart(target, run_subprocess, kill=False)
        return

    kill_code, kill_output = run_subprocess(["launchctl", "kill", "SIGTERM", target], None)
    if kill_code != 0:
        _log.warning(
            "launchctl kill SIGTERM failed for %s (exit=%d): %s",
            target,
            kill_code,
            kill_output.strip(),
        )

    deadline = monotonic() + max(0.0, graceful_timeout_s)
    while True:
        current_pid = query_launchctl_pid(target, run_subprocess)
        if current_pid is None:
            _run_kickstart(target, run_subprocess, kill=False)
            return
        if current_pid != old_pid:
            return
        if monotonic() >= deadline:
            _log.warning(
                "Service %s (pid=%d) did not exit within %.1fs after SIGTERM; "
                "falling back to launchctl kickstart -k",
                target,
                old_pid,
                graceful_timeout_s,
            )
            _run_kickstart(target, run_subprocess, kill=True)
            return
        sleep(poll_s)
