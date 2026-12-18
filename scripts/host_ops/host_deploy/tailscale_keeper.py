"""Install the `tailscale-keeper` launchd job on each fleet host.

`io.meiva.host.<node>.tailscale-keeper` runs `services.agent_runner.tailscale_keeper.keeper` every
30 seconds from the host's `current` release, in the user's GUI domain (`gui/<uid>`), because
opening Tailscale.app needs a user session. Default is a dry run that prints the plan; `--apply`
writes the plist, loads it, waits for the first state file and unloads it again if none appears.
"""

from __future__ import annotations

import argparse
import json
import plistlib
import shlex
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from base.native_process.umask.masks import UNIT_UMASK
from services.agent_runner.host_deploy.contracts import validate_node_name
from services.agent_runner.host_deploy.plist import validate_clean_plist

from .cutover_bootstrap import Ops
from .fleet_config import FleetHostTarget, load_fleet_config
from .owner_only import OWNER_ONLY_SH

START_INTERVAL_S: Final[int] = 30


class KeeperOps(Protocol):
    """The slice of a host connection the installer needs (`cutover_bootstrap.Ops` provides it)."""

    def user_home(self) -> str: ...
    def read(self, path: str) -> bytes | None: ...
    def write(self, path: str, data: bytes) -> None: ...
    def sh(self, script: str, stdin: bytes = b"") -> tuple[int, bytes]: ...


_LOAD_JOB_SH: Final[str] = """\
set -u
H={home}; A={agents}; S={stage}; L={label}; R={rid}; U=$(id -u)
B="$H/state/backups/tailscale-keeper-$R"; OUT="$H/state/deploy-runs/tailscale-keeper-$R.json"
mkdir -p "$H/state/deploy-runs" "$H/logs" "$B" "$A"
finish() {{ printf '{{"ok":%s,"release_id":"%s","detail":"%s"}}\\n' "$1" "$R" "$2" > "$OUT"; \
[ "$1" = true ]; exit $?; }}
[ -f "$A/$L.plist" ] && private_copy "$A/$L.plist" "$B/$L.plist"
launchctl bootout "gui/$U/$L" >/dev/null 2>&1 || true
rm -f "$H/run/tailscale-state.json"
private_copy "$S/$L.plist" "$A/$L.plist"
for _ in 1 2 3 4 5; do launchctl bootstrap "gui/$U" "$A/$L.plist" && break; sleep 1; done
launchctl kickstart -k "gui/$U/$L" >/dev/null 2>&1 || true
for _ in $(seq 1 {tries}); do
  [ -f "$H/run/tailscale-state.json" ] && finish true ok
  sleep 1
done
launchctl bootout "gui/$U/$L" >/dev/null 2>&1 || true
if [ -f "$B/$L.plist" ]; then private_copy "$B/$L.plist" "$A/$L.plist"; else rm -f "$A/$L.plist"; fi
finish false "no keeper state appeared; unloaded"
"""


def _connect(target: FleetHostTarget, ssh_config: str | None) -> KeeperOps:
    return Ops(target, ssh_config)


def keeper_label(node_name: str) -> str:
    return f"io.meiva.host.{validate_node_name(node_name)}.tailscale-keeper"


@dataclass(frozen=True, slots=True)
class KeeperPlan:
    name: str
    label: str
    plist: bytes = field(repr=False)
    changed: bool

    def report(self) -> dict[str, object]:
        return {"name": self.name, "label": self.label, "changed": self.changed}


def render_keeper_plist(
    *, host_home: Path, user_home: Path, node_name: str, extra_path: str
) -> bytes:
    current = host_home / "current"
    payload: dict[str, object] = {
        "Label": keeper_label(node_name),
        "ProgramArguments": [
            str(current / ".venv" / "bin" / "python"),
            "-m",
            "services.agent_runner.tailscale_keeper.keeper",
        ],
        "StartInterval": START_INTERVAL_S,
        "RunAtLoad": True,
        "Umask": UNIT_UMASK,
        "ProcessType": "Background",
        "WorkingDirectory": str(host_home),
        "StandardOutPath": str(host_home / "logs" / "tailscale-keeper.out.log"),
        "StandardErrorPath": str(host_home / "logs" / "tailscale-keeper.err.log"),
        "EnvironmentVariables": {
            "HOME": str(user_home),
            "PATH": extra_path,
            "MEIVA_HOME": str(host_home),
            "PYTHONPATH": str(current),
        },
    }
    rendered = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)
    validate_clean_plist(rendered)
    return rendered


def plan_target(ops: KeeperOps, target: FleetHostTarget) -> KeeperPlan:
    node = target.node_name or target.name
    label = keeper_label(node)
    rendered = render_keeper_plist(
        host_home=Path(target.host_home),
        user_home=Path(ops.user_home()),
        node_name=node,
        extra_path=target.extra_path,
    )
    installed = ops.read(f"{ops.user_home()}/Library/LaunchAgents/{label}.plist")
    return KeeperPlan(target.name, label, rendered, installed != rendered)


def apply_target(
    ops: KeeperOps, target: FleetHostTarget, plan: KeeperPlan, *, rid: str
) -> dict[str, object]:
    agents = f"{ops.user_home()}/Library/LaunchAgents"
    stage = f"{target.host_home}/state/deploy-staging/tailscale-keeper-{rid}"
    ops.write(f"{stage}/{plan.label}.plist", plan.plist)
    script = OWNER_ONLY_SH + _LOAD_JOB_SH.format(
        home=shlex.quote(target.host_home),
        agents=shlex.quote(agents),
        stage=shlex.quote(stage),
        label=shlex.quote(plan.label),
        rid=shlex.quote(rid),
        tries=60,
    )
    script_path = f"{stage}/install.sh"
    ops.write(script_path, script.encode())
    rc, _out = ops.sh(f"sh {shlex.quote(script_path)}")
    raw = ops.read(f"{target.host_home}/state/deploy-runs/tailscale-keeper-{rid}.json")
    return {"ok": rc == 0, "outcome": raw.decode() if raw else None}


def run(
    targets: Sequence[FleetHostTarget],
    *,
    apply: bool,
    rid: str,
    ssh_config: str | None = None,
    ops_factory: Callable[[FleetHostTarget, str | None], KeeperOps] = _connect,
) -> dict[str, object]:
    rows: list[dict[str, object]] = []
    for target in targets:
        ops = ops_factory(target, ssh_config)
        plan = plan_target(ops, target)
        row = plan.report()
        if apply and plan.changed:
            row["apply"] = apply_target(ops, target, plan, rid=rid)
        rows.append(row)
    ok = all(_applied_ok(row) for row in rows)
    return {"mode": "apply" if apply else "dry-run", "ok": ok, "targets": rows}


def _applied_ok(row: dict[str, object]) -> bool:
    applied = row.get("apply")
    return applied is None or (isinstance(applied, dict) and applied.get("ok") is True)  # pyright: ignore[reportUnknownMemberType]


class _Args(argparse.Namespace):
    config: Path
    targets: str | None
    ssh_config: str | None
    apply: bool


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--targets")
    _ = parser.add_argument("--ssh-config")
    mode = parser.add_mutually_exclusive_group()
    _ = mode.add_argument("--apply", action="store_true")
    _ = mode.add_argument("--dry-run", dest="apply", action="store_false")
    args = parser.parse_args(list(argv), namespace=_Args())
    hosts = load_fleet_config(args.config.expanduser()).hosts
    names = args.targets.split(",") if args.targets else list(hosts)
    if unknown := [n for n in names if n not in hosts]:
        parser.error(f"unknown targets: {', '.join(unknown)}")
    rid = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report = run([hosts[n] for n in names], apply=args.apply, rid=rid, ssh_config=args.ssh_config)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] is True else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
