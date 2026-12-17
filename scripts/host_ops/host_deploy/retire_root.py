"""Stop the legacy `meiva_root` supervisor on each fleet host, and bring it back on request.

`meiva_root` is not a launchd job of its own. The permissions helper (`com.meiva.permissions-helper.*`,
which stays: it is the TCC ancestor of the whole agent tree) holds a *root seed* and keeps one
`meiva_root` child alive; that child supervises the legacy `pty_sessions` daemon, the
`meiva_cloudflared` watchdog and the `meiva_tailscale` watchdog. There is no plist to unload. The only
durable way to stop it is the helper's `root_stop` call, which stores a stop intent so neither a helper
restart nor a reboot brings it back. Re-seeding the root clears that intent, which is the rollback.

Phases, all dry runs until `--apply`:

* `stop` (default): refuse unless every duty of the old root has a host_deploy-managed replacement
  (pty-sessions sidecar, tailscale-keeper when the host has Tailscale, the managed cloudflared job when
  the host has a tunnel), back up the root seed, stop the root through the helper, verify, and roll back
  by re-seeding if the verification fails. A host with no root, or one already durably stopped, is a
  no-op, so a re-run changes nothing.
* `--rollback <run id>`: re-seed the root from the seed that run backed up. It needs `~/.meiva/source`
  intact, so delete that directory only after the whole fleet is done.

The seed holds the root's environment (secrets). It is copied with mode 0600 into
`<host_home>/state/backups/retire-root-<run id>/` and is never printed.

The `ctl` subcommand is what runs on the host, from its `current` release, to talk to the helper.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.port_table import FIXED_PORTS
from base.host.permissions_helper.client import PermissionsHelperClient
from base.host.permissions_helper.wire import RootSeedConfig, RootStatus
from base.paths import permissions_helper_socket
from services.agent_runner.host_deploy.contracts import validate_node_name
from services.agent_runner.tailscale_keeper.keeper import STATE_MAX_AGE_S

from .cutover_bootstrap import Ops
from .fleet_config import FleetHostTarget, load_fleet_config
from .tailscale_keeper import keeper_label

ROOT_SEED_NAME: Final[str] = "seed.json"
_SEED_KEYS: Final[frozenset[str]] = frozenset({"argv", "cwd", "run_dir", "stdout", "stderr", "env"})
# The bracket keeps `pgrep -f` from matching the probe shell, whose own argv carries this text.
ROOT_PROCESS_PATTERN: Final[str] = "[s]ervices.supervision.meiva_root"
# States in which the helper has no live root and a standing stop intent (or no root at all).
_QUIET_STATES: Final[frozenset[str]] = frozenset({"stopped", "unseeded"})
_STOP_WAIT_S: Final[float] = 60.0
_SEED_WAIT_S: Final[float] = 60.0


class RootOps(Protocol):
    """The slice of a host connection the controller needs (`cutover_bootstrap.Ops` provides it)."""

    def sh(self, script: str, stdin: bytes = b"") -> tuple[int, bytes]: ...
    def read(self, path: str) -> bytes | None: ...


class RootControl(Protocol):
    """The slice of the permissions helper client the host side uses."""

    def root_status(self) -> RootStatus: ...
    def stop_root(self) -> RootStatus: ...
    def seed_root(self, config: RootSeedConfig) -> RootStatus: ...


def public_status(status: Mapping[str, object]) -> dict[str, object]:
    """A root status without its seed report; the seed names the root's argv, never print more."""
    return {k: v for k, v in status.items() if k != "seed"}


def _text(raw: Mapping[str, object], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"root seed {key} must be a non-empty string")
    return value


def _text_list(value: object, *, key: str) -> list[str]:
    if not is_object_list(value) or not value or not all(isinstance(v, str) for v in value):
        raise ValueError(f"root seed {key} must be a non-empty list of strings")
    return [str(v) for v in value]


def load_seed(raw: bytes) -> RootSeedConfig:
    """The helper's own seed file, validated at the boundary: unknown or missing keys fail."""
    loaded = object_of(json.loads, raw.decode("utf-8"))
    if not is_object_dict(loaded):
        raise ValueError("root seed is not a JSON object")
    if unknown := sorted(set(loaded) - _SEED_KEYS):
        raise ValueError(f"root seed has unknown keys: {', '.join(unknown)}")
    if missing := sorted(_SEED_KEYS - {"env"} - set(loaded)):
        raise ValueError(f"root seed lacks keys: {', '.join(missing)}")
    seed: RootSeedConfig = {
        "argv": _text_list(loaded["argv"], key="argv"),
        "cwd": _text(loaded, "cwd"),
        "run_dir": _text(loaded, "run_dir"),
        "stdout": _text(loaded, "stdout"),
        "stderr": _text(loaded, "stderr"),
    }
    env = loaded.get("env")
    if env is not None:
        if not is_object_dict(env) or not all(isinstance(v, str) for v in env.values()):
            raise ValueError("root seed env must be an object of strings")
        seed["env"] = {k: str(v) for k, v in env.items()}
    return seed


def _await_state(
    client: RootControl,
    done: Callable[[Mapping[str, object]], bool],
    *,
    wait_s: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> RootStatus:
    deadline = monotonic() + wait_s
    while True:
        status = client.root_status()
        if done(status) or monotonic() >= deadline:
            return status
        sleep(1.0)


def stop_root_once(
    client: RootControl,
    *,
    wait_s: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> dict[str, object]:
    """Durably stop the root; a no-op when there is none or it is already durably stopped."""
    before = client.root_status()
    state = before["state"]
    if state == "unseeded":
        return {"outcome": "no-root", "status": public_status(before)}
    if state == "conflict":
        raise RuntimeError("root custody is foreign or lost; the helper refuses to stop it")
    if state == "stopped" and before["stop_requested"]:
        return {"outcome": "already-stopped", "status": public_status(before)}
    _ = client.stop_root()
    after = _await_state(
        client,
        lambda s: s["state"] == "stopped" and s["stop_requested"] is True,
        wait_s=wait_s,
        sleep=sleep,
        monotonic=monotonic,
    )
    if after["state"] != "stopped":
        raise RuntimeError(f"root did not stop within {wait_s:.0f}s (state {after['state']})")
    return {"outcome": "stopped", "status": public_status(after)}


def reseed_root_once(
    client: RootControl,
    seed: RootSeedConfig,
    *,
    wait_s: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> dict[str, object]:
    """Seed the root again (this clears a stop intent); a no-op while it already runs."""
    before = client.root_status()
    if before["state"] == "running" and not before["stop_requested"]:
        return {"outcome": "already-running", "status": public_status(before)}
    _ = client.seed_root(seed)
    after = _await_state(
        client,
        lambda s: s["state"] == "running",
        wait_s=wait_s,
        sleep=sleep,
        monotonic=monotonic,
    )
    if after["state"] != "running":
        raise RuntimeError(f"root is not running after re-seeding (state {after['state']})")
    return {"outcome": "reseeded", "status": public_status(after)}


PROBE_SH: Final[str] = """\
U=$(id -u); H={home}
loaded() {{ launchctl print "gui/$U/$1" >/dev/null 2>&1 && echo 1 || echo 0; }}
echo "pty=$(loaded {pty_label})"
echo "keeper=$(loaded {keeper_label})"
echo "cloudflared_label=$(loaded {cloudflared_label})"
echo "now=$(date +%s)"
echo "keeper_checked_at=$(sed -n 's/.*"checked_at": *\\([0-9.]*\\).*/\\1/p' "$H/run/tailscale-state.json" 2>/dev/null | head -1)"
{{ command -v tailscale >/dev/null 2>&1 || [ -d /Applications/Tailscale.app ]; }} && echo tailscale=1 || echo tailscale=0
[ -f "$HOME/.cloudflared/config.yml" ] && echo tunnel_config=1 || echo tunnel_config=0
pgrep -x cloudflared >/dev/null 2>&1 && echo tunnel_running=1 || echo tunnel_running=0
pgrep -f {root_pattern} >/dev/null 2>&1 && echo root_process=1 || echo root_process=0
[ -f {seed_file} ] && echo seed_file=1 || echo seed_file=0
"""

_BACKUP_SH: Final[str] = """\
set -eu
umask 077
mkdir -p {backup_dir}
cp -p {seed_file} {backup_dir}/{seed_name}
chmod 600 {backup_dir}/{seed_name}
"""


def parse_facts(raw: bytes) -> dict[str, str]:
    pairs = (line.partition("=") for line in raw.decode(errors="replace").splitlines())
    return {key: value.strip() for key, sep, value in pairs if sep}


def pty_label(node: str) -> str:
    return f"io.meiva.host.{node}.sidecar.pty-sessions"


def cloudflared_label(node: str) -> str:
    return f"io.meiva.host.{node}.sidecar.cloudflared"


def blockers(facts: Mapping[str, str], *, accept_tunnel_gap: bool) -> list[str]:
    """Why the root must not be stopped yet: a duty of the root with no managed replacement."""
    out: list[str] = []
    if facts.get("seed_file") != "1":
        out.append("the root seed file is missing, so the stop could not be rolled back")
    if facts.get("pty") != "1":
        out.append("the managed pty-sessions sidecar is not loaded")
    if facts.get("tailscale") == "1":
        checked = facts.get("keeper_checked_at", "")
        fresh = bool(checked) and float(facts["now"]) - float(checked) <= STATE_MAX_AGE_S
        if facts.get("keeper") != "1" or not fresh:
            out.append("the tailscale-keeper job is not loaded and reporting")
    tunnel = facts.get("tunnel_config") == "1" or facts.get("tunnel_running") == "1"
    if tunnel and facts.get("cloudflared_label") != "1" and not accept_tunnel_gap:
        out.append(
            "this host serves a tunnel and the managed cloudflared job is not loaded; the public "
            "hostname drops when the root stops until the single-origin switch (pass "
            "--accept-tunnel-gap to take that gap)"
        )
    return out


def _ctl(target: FleetHostTarget, legacy_home: Path, action: str, *extra: str) -> str:
    q, current = shlex.quote, f"{target.host_home}/current"
    env = f"MEIVA_CONFIG_FETCH=skip MEIVA_HOME={q(str(legacy_home))} PYTHONPATH={q(current)}"
    sock = permissions_helper_socket(legacy_home, FIXED_PORTS["permissions_helper"])
    return (
        f"cd {q(current)} && {env} {q(current)}/.venv/bin/python -m "
        f"scripts.host_ops.host_deploy.retire_root ctl {action} --socket {q(str(sock))} "
        + " ".join(q(e) for e in extra)
    ).strip()


def _run_ctl(ops: RootOps, command: str) -> tuple[int, dict[str, object]]:
    rc, out = ops.sh(command)
    lines = out.decode(errors="replace").strip().splitlines()
    try:
        parsed = object_of(json.loads, lines[-1]) if lines else None
    except ValueError:
        parsed = None
    return rc, parsed if is_object_dict(parsed) else {
        "error": (out.decode(errors="replace"))[-300:]
    }


def _probe(ops: RootOps, target: FleetHostTarget, node: str, seed_file: Path) -> dict[str, str]:
    q = shlex.quote
    script = PROBE_SH.format(
        home=q(target.host_home),
        pty_label=q(pty_label(node)),
        keeper_label=q(keeper_label(node)),
        cloudflared_label=q(cloudflared_label(node)),
        root_pattern=q(ROOT_PROCESS_PATTERN),
        seed_file=q(str(seed_file)),
    )
    return parse_facts(ops.sh(script)[1])


def backup_dir(target: FleetHostTarget, rid: str) -> str:
    return f"{target.host_home}/state/backups/retire-root-{rid}"


def run_target(
    ops: RootOps,
    target: FleetHostTarget,
    *,
    apply: bool,
    rid: str,
    legacy_home: Path,
    accept_tunnel_gap: bool,
) -> dict[str, object]:
    node = validate_node_name(target.node_name or target.name)
    seed_file = legacy_home / "run" / "meiva-root" / ROOT_SEED_NAME
    rc, status = _run_ctl(ops, _ctl(target, legacy_home, "status"))
    row: dict[str, object] = {"name": target.name, "root": status}
    if rc != 0 or "state" not in status:
        row["blocked"] = ["the helper is unreachable or the current release has no retire_root"]
        return row
    if status["state"] in _QUIET_STATES and (
        status["state"] == "unseeded" or status.get("stop_requested") is True
    ):
        row["action"] = "none"
        return row
    facts = _probe(ops, target, node, seed_file)
    row["action"] = "stop"
    if why := blockers(facts, accept_tunnel_gap=accept_tunnel_gap):
        row["blocked"] = why
        return row
    if not apply:
        return row
    row["apply"] = _apply_stop(
        ops, target, node, rid, legacy_home, seed_file, accept_tunnel_gap=accept_tunnel_gap
    )
    return row


def _apply_stop(
    ops: RootOps,
    target: FleetHostTarget,
    node: str,
    rid: str,
    legacy_home: Path,
    seed_file: Path,
    *,
    accept_tunnel_gap: bool,
) -> dict[str, object]:
    q, dest = shlex.quote, backup_dir(target, rid)
    rc, _out = ops.sh(
        _BACKUP_SH.format(backup_dir=q(dest), seed_file=q(str(seed_file)), seed_name=ROOT_SEED_NAME)
    )
    if rc != 0:
        return {"ok": False, "detail": "could not back up the root seed; nothing was changed"}
    rc, stopped = _run_ctl(ops, _ctl(target, legacy_home, "stop", "--wait", str(_STOP_WAIT_S)))
    facts = _probe(ops, target, node, seed_file)
    problems = [] if rc == 0 else [f"stop failed: {stopped.get('error', stopped)}"]
    if facts.get("root_process") != "0":
        problems.append("a meiva_root process is still running")
    # The root's own children are gone now; only the managed replacements may remain.
    problems += [b for b in blockers(facts, accept_tunnel_gap=accept_tunnel_gap) if "seed" not in b]
    if problems:
        back = _reseed(ops, target, legacy_home, f"{dest}/{ROOT_SEED_NAME}")
        return {"ok": False, "detail": "; ".join(problems), "rolled_back": back, "backup": dest}
    return {"ok": True, "outcome": stopped.get("outcome"), "backup": dest}


def _reseed(
    ops: RootOps, target: FleetHostTarget, legacy_home: Path, seed: str
) -> dict[str, object]:
    cmd = _ctl(target, legacy_home, "reseed", "--seed", seed, "--wait", str(_SEED_WAIT_S))
    rc, out = _run_ctl(ops, cmd)
    return {"ok": rc == 0, **out}


def rollback_target(
    ops: RootOps, target: FleetHostTarget, *, rid: str, legacy_home: Path, apply: bool
) -> dict[str, object]:
    seed = f"{backup_dir(target, rid)}/{ROOT_SEED_NAME}"
    present = ops.read(seed) is not None
    row: dict[str, object] = {"name": target.name, "action": "reseed", "backup_present": present}
    if not present:
        row["blocked"] = [f"no root seed backup for run {rid}"]
    elif apply:
        row["apply"] = _reseed(ops, target, legacy_home, seed)
    return row


def run(
    targets: Sequence[FleetHostTarget],
    *,
    apply: bool,
    rid: str,
    rollback_rid: str | None = None,
    accept_tunnel_gap: bool = False,
    legacy_home: Path | None = None,
    ssh_config: str | None = None,
    ops_factory: Callable[[FleetHostTarget, str | None], RootOps] = Ops,
) -> dict[str, object]:
    rows: list[dict[str, object]] = []
    for target in targets:
        ops = ops_factory(target, ssh_config)
        home = legacy_home or Path(target.host_home).parent
        if rollback_rid is not None:
            rows.append(
                rollback_target(ops, target, rid=rollback_rid, legacy_home=home, apply=apply)
            )
        else:
            rows.append(
                run_target(
                    ops,
                    target,
                    apply=apply,
                    rid=rid,
                    legacy_home=home,
                    accept_tunnel_gap=accept_tunnel_gap,
                )
            )
    ok = all(_row_ok(row) for row in rows)
    return {"mode": "apply" if apply else "dry-run", "ok": ok, "targets": rows}


def _row_ok(row: Mapping[str, object]) -> bool:
    applied = row.get("apply")
    if applied is None:
        return not row.get("blocked")
    return is_object_dict(applied) and applied.get("ok") is True


class _CtlArgs(argparse.Namespace):
    action: str
    socket: Path
    seed: Path | None
    wait: float


class _Args(argparse.Namespace):
    config: Path
    targets: str | None
    ssh_config: str | None
    legacy_home: Path | None
    accept_tunnel_gap: bool
    rollback: str | None
    apply: bool


def ctl_main(argv: Sequence[str]) -> int:
    """Host side: one helper call, one JSON line. Runs from the host's `current` release."""
    parser = argparse.ArgumentParser(prog="retire_root ctl")
    _ = parser.add_argument("action", choices=("status", "stop", "reseed"))
    _ = parser.add_argument("--socket", type=Path, required=True)
    _ = parser.add_argument("--seed", type=Path)
    _ = parser.add_argument("--wait", type=float, default=_STOP_WAIT_S)
    args = parser.parse_args(list(argv), namespace=_CtlArgs())
    client = PermissionsHelperClient(args.socket)
    try:
        if args.action == "status":
            result: dict[str, object] = public_status(client.root_status())
        elif args.action == "stop":
            result = stop_root_once(
                client, wait_s=args.wait, sleep=time.sleep, monotonic=time.monotonic
            )
        else:
            if args.seed is None:
                parser.error("reseed needs --seed")
            seed = load_seed(args.seed.read_bytes())
            result = reseed_root_once(
                client, seed, wait_s=args.wait, sleep=time.sleep, monotonic=time.monotonic
            )
    except (RuntimeError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    print(json.dumps(result))
    return 0


def main(argv: Sequence[str]) -> int:
    if argv and argv[0] == "ctl":
        return ctl_main(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--targets")
    _ = parser.add_argument("--ssh-config")
    _ = parser.add_argument("--legacy-home", type=Path)
    _ = parser.add_argument("--accept-tunnel-gap", action="store_true")
    _ = parser.add_argument("--rollback", metavar="RUN_ID")
    _ = parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(list(argv), namespace=_Args())
    hosts = load_fleet_config(args.config.expanduser()).hosts
    names = args.targets.split(",") if args.targets else list(hosts)
    if unknown := [n for n in names if n not in hosts]:
        parser.error(f"unknown targets: {', '.join(unknown)}")
    report = run(
        [hosts[n] for n in names],
        apply=args.apply,
        rid=datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
        rollback_rid=args.rollback,
        accept_tunnel_gap=args.accept_tunnel_gap,
        legacy_home=args.legacy_home,
        ssh_config=args.ssh_config,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] is True else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
