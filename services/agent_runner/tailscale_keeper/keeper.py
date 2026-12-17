"""Tailscale keeper: one reconcile pass per launchd tick, and the state `/healthz` reports.

`io.meiva.host.<node>.tailscale-keeper` runs this module every 30 seconds in the user's GUI
session (opening Tailscale.app needs one). A pass reads `tailscale status --json`; when the
backend is not `Running` it opens Tailscale.app (macOS) and runs `tailscale up`. It never runs
`tailscale down`. The result lands in `<run>/tailscale-state.json`, which the host's `/healthz`
reads without spawning anything: the status stays `ok` (a tailnet outage must not roll back a
deploy), and a not-Running backend shows as `degraded` inside the `tailscale` field.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from base.host.atomic_io import write_text_atomic
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.paths import meiva_home, run_dir

__all__ = [
    "CommandResult",
    "health_extra",
    "health_field",
    "main",
    "parse_backend_state",
    "reconcile_once",
    "run_pass",
    "state_path",
]

_FALLBACK_BINARIES: tuple[Path, ...] = (
    Path("/usr/local/bin/tailscale"),
    Path("/opt/homebrew/bin/tailscale"),
    Path("/usr/bin/tailscale"),
    Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
)
_APP_PATH = Path("/Applications/Tailscale.app")
# Two missed 30 s ticks and a little more: older than this, the keeper is not reporting.
STATE_MAX_AGE_S = 90.0


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str], float], CommandResult]


def state_path(home: Path) -> Path:
    return run_dir(home) / "tailscale-state.json"


def parse_backend_state(raw_stdout: str) -> str | None:
    stripped = raw_stdout.strip()
    if not stripped:
        return None
    try:
        payload = object_of(json.loads, stripped)
    except (ValueError, TypeError):
        return None
    if not is_object_dict(payload):
        return None
    state = payload.get("BackendState")
    return state if isinstance(state, str) else None


def resolve_binary(
    *, which: Callable[[str], str | None], fallbacks: Sequence[Path] = _FALLBACK_BINARIES
) -> str | None:
    found = which("tailscale")
    if found:
        return found
    for candidate in fallbacks:
        if candidate.is_file():
            return str(candidate)
    return None


def run_command(cmd: Sequence[str], timeout_s: float) -> CommandResult:
    try:
        done = subprocess.run(  # noqa: S603
            list(cmd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CommandResult(-1, "", str(exc))
    return CommandResult(done.returncode, done.stdout, done.stderr)


def reconcile_once(
    *,
    which: Callable[[str], str | None],
    is_darwin: bool,
    runner: Runner = run_command,
    app_exists: bool = False,
    fallbacks: Sequence[Path] = _FALLBACK_BINARIES,
) -> tuple[bool, str | None]:
    """One pass: `(cli_present, backend_state)` as observed before any repair.

    A missing CLI is not an error: the host simply has no Tailscale to keep up.
    """
    binary = resolve_binary(which=which, fallbacks=fallbacks)
    if binary is None:
        return False, None
    status = runner([binary, "status", "--json"], 10.0)
    state = parse_backend_state(status.stdout)
    if status.returncode == 0 and state == "Running":
        return True, state
    if status.returncode != 0 and state is None and is_darwin and app_exists:
        _ = runner(["open", "-g", "-a", "Tailscale"], 10.0)
    if state != "Running":
        _ = runner([binary, "up"], 15.0)
    return True, state


def health_field(home: Path, *, now: float) -> dict[str, object]:
    """The `tailscale` field of `/healthz`: `ok`, `degraded`, `absent` or `unknown`."""
    try:
        raw = object_of(json.loads, state_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {"state": "unknown", "reason": "no keeper state"}
    if not is_object_dict(raw):
        return {"state": "unknown", "reason": "unreadable keeper state"}
    checked = raw.get("checked_at")
    if not isinstance(checked, int | float) or now - checked > STATE_MAX_AGE_S:
        return {"state": "unknown", "reason": "keeper state is stale"}
    if raw.get("cli") is not True:
        return {"state": "absent", "checked_at": checked}
    backend = raw.get("backend_state")
    return {
        "state": "ok" if backend == "Running" else "degraded",
        "backend_state": backend if isinstance(backend, str) else None,
        "checked_at": checked,
    }


def health_extra(home: Path, clock_now: Callable[[], datetime]) -> dict[str, object]:
    """The `extra` of the host's health payload: the `tailscale` field, read at request time."""
    return {"tailscale": health_field(home, now=clock_now().timestamp())}


def run_pass(
    home: Path,
    *,
    which: Callable[[str], str | None],
    is_darwin: bool,
    app_exists: bool,
    now: float,
    fallbacks: Sequence[Path] = _FALLBACK_BINARIES,
    runner: Runner = run_command,
) -> None:
    """One reconcile pass, then the state file `/healthz` reads."""
    cli, state = reconcile_once(
        which=which,
        is_darwin=is_darwin,
        runner=runner,
        app_exists=app_exists,
        fallbacks=fallbacks,
    )
    payload = {"cli": cli, "backend_state": state, "checked_at": now}
    try:
        state_path(home).parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(state_path(home), json.dumps(payload))
    except OSError as exc:
        _ = sys.stderr.write(f"tailscale-keeper: cannot write state: {exc}\n")


def main(argv: Sequence[str] | None = None) -> int:
    """The launchd entry: one pass, always exit 0 so a host with no Tailscale is not throttled."""
    _ = argv
    run_pass(
        meiva_home(),
        which=shutil.which,
        is_darwin=sys.platform == "darwin",
        app_exists=_APP_PATH.exists(),
        now=time.time(),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
