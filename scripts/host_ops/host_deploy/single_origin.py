"""Switch a host to the single-origin front door, then retire the old split routing.

The Agent Host browser port serves the web console itself (`--web-upstream-port`), the web
server stays on loopback, and one managed `cloudflared` job points the public hostnames at that
port. Default is a dry run that only reads the target and prints the plan; `--apply` runs one
self-contained shell script per phase that backs up what it replaces and rolls back on a failed
check. Phases are separate on purpose: `switch` changes what serves traffic, `retire` removes the
old httpd routing jobs only after the new public ingress was confirmed by a person.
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
from typing import Final

from services.agent_runner.host_deploy.plist import (
    cloudflared_plist_label,
    render_cloudflared_config,
    render_cloudflared_plist,
    validate_clean_plist,
)

from .cutover_bootstrap import Ops
from .fleet_config import FleetHostTarget, SingleOriginTarget, load_fleet_config
from .owner_only import OWNER_ONLY_SH

_FORBIDDEN_RETIRE_PREFIX: Final[str] = "io.meiva.host."

_COMMON_SH: Final[str] = """\
set -u
H={home}; A={agents}; S={stage}; R={rid}; U=$(id -u)
B="$H/state/backups/single-origin-$R"; OUT="$H/state/deploy-runs/single-origin-$R.json"
mkdir -p "$H/state/deploy-runs" "$B"
finish() {{ printf '{{"ok":%s,"release_id":"%s","detail":"%s"}}\\n' "$1" "$R" "$2" > "$OUT"; \
[ "$1" = true ]; exit $?; }}
boot() {{ for _ in 1 2 3 4 5; do launchctl bootstrap "gui/$U" "$A/$1.plist" && break; sleep 1; done
  launchctl kickstart -k "gui/$U/$1"; }}
reload() {{ launchctl bootout "gui/$U/$1" >/dev/null 2>&1 || true; sleep 1; boot "$1"; }}
"""

_SWITCH_SH: Final[str] = (
    _COMMON_SH
    + """\
HL={host_label}; WL={web_label}; CL={cloudflared_label}
restart_host() {{
  pid=$(launchctl list | awk -v l="$HL" '$3==l && $1!="-" {{print $1}}')
  if [ -n "$pid" ]; then launchctl kill SIGTERM "gui/$U/$HL"
    for _ in $(seq 1 60); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    kill -0 "$pid" 2>/dev/null && launchctl kickstart -k "gui/$U/$HL"
  fi
  reload "$HL"; }}
if [ -n "$CL" ] && ! launchctl print "gui/$U/$CL" >/dev/null 2>&1 && pgrep -x cloudflared >/dev/null; then
  finish false "a cloudflared process is already running outside $CL; stop it first"
fi
for f in "$HL.plist" "$WL.plist" {cloudflared_file}; do
  [ -f "$A/$f" ] && private_copy "$A/$f" "$B/$f"
done
[ -f "$H/cloudflared/config.yml" ] && private_copy "$H/cloudflared/config.yml" "$B/cloudflared-config.yml"
rollback() {{
  for f in "$HL.plist" "$WL.plist"; do [ -f "$B/$f" ] && private_copy "$B/$f" "$A/$f"; done
  if [ -n "$CL" ]; then
    launchctl bootout "gui/$U/$CL" >/dev/null 2>&1 || true
    if [ -f "$B/$CL.plist" ]; then private_copy "$B/$CL.plist" "$A/$CL.plist"; else rm -f "$A/$CL.plist"; fi
    [ -f "$B/cloudflared-config.yml" ] \\
    && private_copy "$B/cloudflared-config.yml" "$H/cloudflared/config.yml"
  fi
  reload "$WL"; restart_host; }}
private_copy "$S/$HL.plist" "$A/$HL.plist"; private_copy "$S/$WL.plist" "$A/$WL.plist"
reload "$WL"; restart_host
ok=false
for _ in $(seq 1 {tries}); do
  curl -fsS "http://127.0.0.1:{browser_port}/healthz" >/dev/null 2>&1 \\
  && [ "$(curl -s -o /dev/null -w '%{{http_code}}' http://127.0.0.1:{web_port}/login)" = 200 ] \\
  && [ "$(curl -s -o /dev/null -w '%{{http_code}}' http://127.0.0.1:{browser_port}/login)" = 200 ] \\
  && ok=true && break
  sleep 2
done
if [ "$ok" != true ]; then rollback; finish false "single origin did not answer; rolled back"; fi
if [ -n "$CL" ]; then
  mkdir -p "$H/cloudflared" "$H/logs"
  private_copy "$S/cloudflared-config.yml" "$H/cloudflared/config.yml"
  private_copy "$S/$CL.plist" "$A/$CL.plist"; reload "$CL"; sleep 3
  if ! launchctl list | awk -v l="$CL" '$3==l && $1!="-" {{f=1}} END {{exit !f}}'; then
    rollback; finish false "cloudflared did not stay up; rolled back"
  fi
fi
finish true ok
"""
)

_RETIRE_SH: Final[str] = (
    _COMMON_SH
    + """\
mkdir -p "$B/retired"
for l in {labels}; do
  launchctl bootout "gui/$U/$l" >/dev/null 2>&1 || true
  [ -f "$A/$l.plist" ] && mv "$A/$l.plist" "$B/retired/$l.plist"
done
finish true ok
"""
)


@dataclass(frozen=True, slots=True)
class SingleOriginPlan:
    name: str
    host_plist: bytes = field(repr=False)
    web_plist: bytes = field(repr=False)
    cloudflared_config: str | None
    cloudflared_plist: bytes | None = field(repr=False)
    cloudflared_label: str | None
    retire: tuple[str, ...]
    changes: tuple[str, ...]

    def report(self) -> dict[str, object]:
        return {
            "name": self.name,
            "changes": list(self.changes),
            "cloudflared": self.cloudflared_label,
            "retire": list(self.retire),
        }


def _load(raw: bytes) -> dict[str, object]:
    loaded: object = plistlib.loads(raw)  # pyright: ignore[reportAny]
    if not isinstance(loaded, dict):
        raise TypeError("plist root is not a dict")
    return {str(k): v for k, v in loaded.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def _args(plist: dict[str, object]) -> list[str]:
    value = plist.get("ProgramArguments")
    return [str(v) for v in value] if isinstance(value, list) else []  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def set_flag(args: Sequence[str], flag: str, value: str) -> list[str]:
    """`args` with `flag value` set in place, or appended; any other occurrence is untouched."""
    out = list(args)
    if flag in out and out.index(flag) + 1 < len(out):
        out[out.index(flag) + 1] = value
    else:
        out += [flag, value]
    return out


def _dump(plist: dict[str, object]) -> bytes:
    rendered = plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=False)
    validate_clean_plist(rendered)
    return rendered


def _single_origin(target: FleetHostTarget) -> SingleOriginTarget:
    config = target.single_origin
    if config is None:
        raise ValueError(f"{target.name}: no single_origin block in the fleet config")
    if target.web_label is None:
        raise ValueError(f"{target.name}: single origin needs a web_label")
    if target.browser_port == target.web_port:
        raise ValueError(f"{target.name}: browser_port and web_port must differ")
    if bad := [v for v in config.retire_labels if v.startswith(_FORBIDDEN_RETIRE_PREFIX)]:
        raise ValueError(f"{target.name}: refusing to retire managed labels: {', '.join(bad)}")
    return config


def plan_target(ops: Ops, target: FleetHostTarget) -> SingleOriginPlan:
    config = _single_origin(target)
    web_label = target.web_label or ""
    agents = f"{ops.user_home()}/Library/LaunchAgents"
    host_raw = ops.read(f"{agents}/{target.host_label}.plist")
    web_raw = ops.read(f"{agents}/{web_label}.plist")
    if host_raw is None or web_raw is None:
        raise ValueError(f"{target.name}: host and web plists must be installed first")
    port, web_port = str(target.browser_port), str(target.web_port)

    host = _load(host_raw)
    host_args = set_flag(_args(host), "--browser-port", port)
    host["ProgramArguments"] = set_flag(host_args, "--web-upstream-port", web_port)

    web = _load(web_raw)
    web_args = set_flag(_args(web), "--port", web_port)
    web_args = set_flag(web_args, "--gateway-port", port)
    web["ProgramArguments"] = set_flag(web_args, "--host", "127.0.0.1")
    env = web.get("EnvironmentVariables")
    environment = {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    environment["MEIVA_NODE_GATEWAY_URL"] = f"http://127.0.0.1:{port}"
    web["EnvironmentVariables"] = environment

    host_new, web_new = _dump(host), _dump(web)
    changes = tuple(
        name
        for name, new, old in (("host", host_new, host_raw), ("web", web_new, web_raw))
        if _load(new) != _load(old)
    )
    cf_config = cf_plist = cf_label = None
    if config.cloudflared is not None:
        node = target.node_name or target.name
        home = Path(target.host_home)
        config_path = home / "cloudflared" / "config.yml"
        cf_label = cloudflared_plist_label(node)
        cf_config = render_cloudflared_config(
            tunnel=config.cloudflared.tunnel,
            credentials_file=Path(config.cloudflared.credentials_file),
            hostnames=config.cloudflared.hostnames,
            origin_port=target.browser_port,
            access_team=config.cloudflared.access_team,
            access_aud=config.cloudflared.access_aud,
            protocol=config.cloudflared.protocol,
            path_rules=dict(config.cloudflared.path_rules),
        )
        cf_plist = render_cloudflared_plist(
            host_home=home,
            user_home=Path(ops.user_home()),
            cloudflared_bin=Path(config.cloudflared.bin),
            config_path=config_path,
            node_name=node,
            extra_path=target.extra_path,
        )
        changes += ("cloudflared",)
    return SingleOriginPlan(
        target.name, host_new, web_new, cf_config, cf_plist, cf_label, config.retire_labels, changes
    )


def switch_script(
    target: FleetHostTarget, plan: SingleOriginPlan, *, agents: str, stage: str, rid: str
) -> str:
    q = shlex.quote
    return OWNER_ONLY_SH + _SWITCH_SH.format(
        home=q(target.host_home),
        agents=q(agents),
        stage=q(stage),
        rid=q(rid),
        host_label=q(target.host_label),
        web_label=q(target.web_label or ""),
        cloudflared_label=q(plan.cloudflared_label or ""),
        cloudflared_file=q(f"{plan.cloudflared_label}.plist") if plan.cloudflared_label else '""',
        tries=max(1, int(target.health_timeout_s / 2)),
        browser_port=target.browser_port,
        web_port=target.web_port,
    )


def retire_script(
    target: FleetHostTarget, plan: SingleOriginPlan, *, agents: str, stage: str, rid: str
) -> str:
    q = shlex.quote
    return OWNER_ONLY_SH + _RETIRE_SH.format(
        home=q(target.host_home),
        agents=q(agents),
        stage=q(stage),
        rid=q(rid),
        labels=" ".join(q(label) for label in plan.retire),
    )


def apply_target(
    ops: Ops, target: FleetHostTarget, plan: SingleOriginPlan, *, phase: str, rid: str
) -> dict[str, object]:
    agents = f"{ops.user_home()}/Library/LaunchAgents"
    stage = f"{target.host_home}/state/deploy-staging/single-origin-{rid}"
    if phase == "retire":
        script = retire_script(target, plan, agents=agents, stage=stage, rid=rid)
    else:
        ops.write(f"{stage}/{target.host_label}.plist", plan.host_plist)
        ops.write(f"{stage}/{target.web_label}.plist", plan.web_plist)
        if plan.cloudflared_plist is not None and plan.cloudflared_config is not None:
            ops.write(f"{stage}/{plan.cloudflared_label}.plist", plan.cloudflared_plist)
            ops.write(f"{stage}/cloudflared-config.yml", plan.cloudflared_config.encode())
        script = switch_script(target, plan, agents=agents, stage=stage, rid=rid)
    script_path = f"{stage}/{phase}.sh"
    ops.write(script_path, script.encode())
    rc, _out = ops.sh(f"sh {shlex.quote(script_path)}")
    raw = ops.read(f"{target.host_home}/state/deploy-runs/single-origin-{rid}.json")
    return {"ok": rc == 0, "outcome": raw.decode() if raw else None}


def run(
    targets: Sequence[FleetHostTarget],
    *,
    apply: bool,
    phase: str,
    rid: str,
    ssh_config: str | None = None,
    ops_factory: Callable[[FleetHostTarget, str | None], Ops] = Ops,
) -> dict[str, object]:
    rows: list[dict[str, object]] = []
    for target in targets:
        ops = ops_factory(target, ssh_config)
        plan = plan_target(ops, target)
        row = plan.report()
        if apply:
            row["apply"] = apply_target(ops, target, plan, phase=phase, rid=rid)
        rows.append(row)
    return {"mode": "apply" if apply else "dry-run", "phase": phase, "targets": rows}


class _Args(argparse.Namespace):
    config: Path
    targets: str | None
    ssh_config: str | None
    apply: bool
    phase: str


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--targets")
    _ = parser.add_argument("--ssh-config")
    _ = parser.add_argument("--phase", choices=("switch", "retire"), default="switch")
    mode = parser.add_mutually_exclusive_group()
    _ = mode.add_argument("--apply", action="store_true")
    _ = mode.add_argument("--dry-run", dest="apply", action="store_false")
    args = parser.parse_args(list(argv), namespace=_Args())
    hosts = load_fleet_config(args.config.expanduser()).hosts
    names = args.targets.split(",") if args.targets else list(hosts)
    if unknown := [n for n in names if n not in hosts]:
        parser.error(f"unknown targets: {', '.join(unknown)}")
    rid = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    chosen = [hosts[n] for n in names if hosts[n].single_origin is not None]
    report = run(chosen, apply=args.apply, phase=args.phase, rid=rid, ssh_config=args.ssh_config)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
