"""One-shot fleet bootstrap: sidecar plist migration plus the unified `deploy.git` cutover.

Default is a dry run that only reads the targets and prints the full JSON plan. `--apply` stages
`<host_home>/releases/<release_id>` from a git bundle, fills the shared pools, then runs one
self-contained shell script that backs up plists, flips `current`, reloads services and verifies
health. With `--detached-local` that script runs in its own session on the local host so an agent
living inside the restarted services is not killed mid-cutover.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import pwd
import secrets
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from base.native_process.code_version import first_parent_count
from base.native_process.loaded_commit import ReleaseRecord
from services.agent_runner.host_deploy.git_store import (
    release_ref,
    stage_controller_git_bundles,
)
from services.agent_runner.host_deploy.meiva_entry import LAUNCHER
from services.agent_runner.host_deploy.plist import (
    BINARY_KINDS,
    SIDECAR_MODULES,
    render_sidecar_plist,
    validate_clean_plist,
)

from .cluster_token import (
    HostConfigPlan,
    choose_cluster_token,
    config_shell_args,
    plan_config_files,
    read_held_token,
    write_private,
)
from .fleet_config import FleetHostTarget, load_fleet_config
from .fleet_services import FleetServices, wanted_kinds
from .sidecar_units import LGTM_KINDS, lgtm_refusal, recipe_for, shell_probe

SIDECAR_HEALTH_PORT: Final[int] = 18281
_HERE: Final[Path] = Path(__file__).resolve().parent

_POOLS_PY: Final[str] = """\
import subprocess, sys
from pathlib import Path
from services.agent_runner.host_deploy.shared_pools import (
    ensure_shared_node_modules, ensure_web_build)
def run(args, env, /, *, cwd=None):
    p = subprocess.run(args, env=env, cwd=cwd, capture_output=True, text=True, check=False)
    return p.returncode, p.stdout + p.stderr
home, rel, pnpm = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
node, port, extra = Path(sys.argv[4]), int(sys.argv[5]), sys.argv[6]
kw = dict(pnpm_bin=pnpm, run=run, node_bin=node, gateway_port=port, extra_path=extra)
ensure_shared_node_modules(home, rel, **kw)
ensure_web_build(home, rel, **kw)
"""

# Drain exit codes. Proceed: 0 drained, 3 still running on a host that settles them on SIGTERM,
# 4 no listener on the local port (the host is not running). Refuse: 6 still running on a host
# with no quiesce route, and every other code (5 quiesce failed, 1 the snippet raised, 255 ssh).
_DRAIN_PROCEED: Final[frozenset[int]] = frozenset({0, 3, 4})
# Runs under the staged release's venv against the running host's config, full or shrunk.
_DRAIN_PY: Final[str] = """\
import json, sys, time, urllib.error, urllib.request
from pathlib import Path
from services.agent_runner.agent_host.invocation.host_runtime.config import read_local_token
from services.agent_runner.host_deploy.contracts import resolve_host_config_path
from services.agent_runner.host_deploy.node_deploy import (
    count_running_turns, running_host_local_endpoint)
home, wait = Path(sys.argv[1]), float(sys.argv[2])
config = resolve_host_config_path(home)
port, token_file = running_host_local_endpoint(config)
head = {"Authorization": "Bearer " + read_local_token(token_file, home=home)}
req = urllib.request.Request(
    f"http://127.0.0.1:{port}/host-local/quiesce", json.dumps({"timeout_s": wait}).encode(), head)
try:
    body = json.load(urllib.request.urlopen(req, timeout=wait + 10))
except urllib.error.HTTPError as err:
    if err.code != 404:
        print(f"quiesce returned HTTP {err.code}")
        sys.exit(5)
    end = time.monotonic() + wait
    while count_running_turns(home, config) > 0 and time.monotonic() < end:
        time.sleep(1)
    sys.exit(6 if count_running_turns(home, config) > 0 else 0)
except urllib.error.URLError as err:
    print(f"quiesce failed: {err.reason}")
    sys.exit(4 if isinstance(err.reason, ConnectionRefusedError) else 5)
except OSError as err:
    print(f"quiesce failed: {err}")
    sys.exit(5)
print(json.dumps(body))
sys.exit(0 if body.get("drained") else 3)
"""

# A fresh release tree has no bytecode, so the new host's first start would compile every module
# it imports while the fleet waits on its health check. Staging compiles it while the old release
# still serves, niced and on two workers; the venv compiles in `uv sync --compile-bytecode`. Paths
# stay relative to the release so the exclusion never matches the host home's own path.
_COMPILE_SOURCE_SH: Final[str] = (
    "nice -n 10 .venv/bin/python -m compileall -q -j 2 -x '/(\\.venv|node_modules|tests?)/' ."
)

_MATERIALIZE_SH: Final[str] = """\
set -eu
H={home}; R={rid}; REF={ref}; G="$H/deploy.git"
mkdir -p "$H/releases"
[ -f "$G/HEAD" ] || git init --bare --quiet "$G"
git --git-dir="$G" fetch --quiet {stage}/{rid}.full.bundle "$REF:$REF"
[ -e "$H/releases/$R" ] || git --git-dir="$G" worktree add --detach --quiet "$H/releases/$R" "$REF"
"""

_CUTOVER_SH: Final[str] = """\
set -u
H={home}; R={rid}; S={stage}; A={agents}; U=$(id -u); B="$H/state/backups/cutover-$R/plists"
OUT="$H/state/deploy-runs/cutover-$R.json"; mkdir -p "$H/state/deploy-runs" "$B" "$H/bin"
finish() {{ printf '{{"ok":%s,"release_id":"%s","detail":"%s"}}\\n' "$1" "$R" "$2" > "$OUT"; \
[ "$1" = true ]; exit $?; }}
CFGS={config_names}; CB="$H/state/backups/cutover-$R/config"
for p in {config_pairs}; do f=${{p%%=*}}
  [ "$(shasum -a 256 "$H/$f" | cut -d' ' -f1)" = "${{p#*=}}" ] \
  || finish false "$f changed since the plan; nothing was changed"
  mkdir -p "$(dirname "$CB/$f")" && cp -p "$H/$f" "$CB/$f" || finish false "could not back up $f"
done
restore_config() {{ for f in $CFGS; do [ -f "$CB/$f" ] && cp -p "$CB/$f" "$H/$f"; done; }}
boot() {{ for _ in 1 2 3 4 5; do launchctl bootstrap "gui/$U" "$A/$1.plist" && break; sleep 1; done
  launchctl kickstart -k "gui/$U/$1"; }}
reload() {{ launchctl bootout "gui/$U/$1" >/dev/null 2>&1 || true; sleep 1; boot "$1"; }}
restart_host() {{
  pid=$(launchctl list | awk -v l={host_label} '$3==l && $1!="-" {{print $1}}')
  if [ -n "$pid" ]; then launchctl kill SIGTERM "gui/$U/{host_label}"
    for _ in $(seq 1 60); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    kill -0 "$pid" 2>/dev/null && launchctl kickstart -k "gui/$U/{host_label}"
  fi
  launchctl kickstart "gui/$U/{host_label}" >/dev/null 2>&1 || true; }}
restart() {{ if launchctl print "gui/$U/$1" >/dev/null 2>&1; then launchctl kickstart -k "gui/$U/$1"
  else boot "$1"; fi; }}
BB="$H/state/backups/cutover-$R/bin"; mkdir -p "$BB"
for f in {backup_files}; do [ -f "$A/$f" ] && cp -p "$A/$f" "$B/$f"; done
for e in node_entry.py web_entry.py; do [ -f "$H/bin/$e" ] && cp -p "$H/bin/$e" "$BB/$e"; done
NEWF=""; for f in {install_files}; do [ -f "$A/$f" ] || NEWF="$NEWF $f"; done
[ -d "$H/current" ] && [ ! -L "$H/current" ] && {{ restart_host; finish false "current is a real directory"; }}
OLD=$(readlink "$H/current" 2>/dev/null || true); OLD_PREV=$(readlink "$H/previous" 2>/dev/null || true)
flip() {{ ln -sfn "$2" "$H/$1.new" && mv -f -h "$H/$1.new" "$H/$1"; }}
rollback() {{
  restore_config
  [ -n "$OLD" ] && flip current "$OLD"; [ -n "$OLD_PREV" ] && flip previous "$OLD_PREV"
  for e in node_entry.py web_entry.py; do [ -f "$BB/$e" ] && cp -p "$BB/$e" "$H/bin/$e"; done
  for f in $NEWF; do launchctl bootout "gui/$U/${{f%.plist}}" >/dev/null 2>&1 || true; rm -f "$A/$f"; done
  RESTORED=" "
  for f in {backup_files}; do
    [ -f "$B/$f" ] && cp -p "$B/$f" "$A/$f" && reload "${{f%.plist}}" && RESTORED="$RESTORED${{f%.plist}} "
  done
  for l in {reload_labels}; do
    case "$RESTORED" in *" $l "*) ;; *) [ -f "$A/$l.plist" ] && restart "$l";; esac
  done
  restart_host
}}
for f in $CFGS; do
  {{ cp -p "$CB/$f" "$H/$f.new" && cat "$S/$f" > "$H/$f.new" && mv -f "$H/$f.new" "$H/$f"; }} \
  || {{ restore_config; finish false "could not install the new $f; nothing was activated"; }}
done
# The staged release imports the Agent registry into host.db before it serves (host-registry.md).
if ! ( cd "$H/releases/$R" && ./.venv/bin/python -m scripts.host_ops.host_deploy host registry \
import --home "$H" ) > "$H/state/deploy-runs/cutover-$R.registry-import.log" 2>&1; then
  restore_config; finish false "registry import failed; nothing was activated"
fi
# It copies the host-local token file to its current name; the old file stays for a rollback.
if ! ( cd "$H/releases/$R" && ./.venv/bin/python -m scripts.host_ops.host_deploy host token-file \
migrate --home "$H" ) > "$H/state/deploy-runs/cutover-$R.token-file.log" 2>&1; then
  [ -n "$CFG" ] && cp -p "$CB/$CFG" "$H/$CFG"; finish false "token-file migrate failed; nothing was activated"
fi
install -m 755 "$S/node_entry.py" "$S/web_entry.py" "$H/bin/"
[ -n "$OLD" ] && flip previous "$OLD"
flip current "releases/$R"
UH={user_home}
{{ mkdir -p "$UH/.local/bin" && ln -sfn "$H/current/bin/meiva" "$UH/.local/bin/meiva.new" \
&& mv -f -h "$UH/.local/bin/meiva.new" "$UH/.local/bin/meiva"; }} || true
for f in {retired_files}; do launchctl bootout "gui/$U/${{f%.plist}}" >/dev/null 2>&1 || true; \
rm -f "$A/$f"; done
for f in {install_files}; do cp "$S/plists/$f" "$A/$f"; done
for l in {reload_labels}; do
  case " {install_labels} " in *" $l "*) reload "$l";; *) restart "$l";; esac
done
restart_host
ok=false
for _ in $(seq 1 {tries}); do
  curl -fsS "http://127.0.0.1:{sidecar_port}/healthz" >/dev/null 2>&1 \
  && curl -fsS "http://127.0.0.1:{browser_port}/healthz" 2>/dev/null | grep -q {sha} \
{web_check}  && ok=true && break
  sleep 2
done
if [ "$ok" != true ]; then
  rollback
  finish false "healthz failed; rolled back current, entrypoints, plists and host config"
fi
rm -rf "$H/web/current" "$H/web/previous" "$H/web/releases"
finish true ok
"""


@dataclass(frozen=True, slots=True)
class SidecarPlan:
    kind: str
    new_label: str
    daemon_args: tuple[str, ...]
    retire: tuple[str, ...]
    changed: bool
    rendered: bytes = field(repr=False)
    blocked: str | None = None


@dataclass(frozen=True, slots=True)
class TargetPlan:
    name: str
    sidecars: tuple[SidecarPlan, ...]
    web_label: str | None
    web_rendered: bytes | None
    host_clean: bool | None
    host_error: str | None
    host_config: HostConfigPlan | None = None
    managed_births: HostConfigPlan | None = None

    def report(self) -> dict[str, object]:
        sidecars = [
            {
                "kind": c.kind,
                "new_label": c.new_label,
                "daemon_args": list(c.daemon_args),
                "retire": list(c.retire),
                "changed": c.changed,
                **({"blocked": c.blocked} if c.blocked else {}),
            }
            for c in self.sidecars
        ]
        return {
            "name": self.name,
            "sidecars": sidecars,
            "web": {"label": self.web_label, "changed": self.web_rendered is not None},
            "host_plist": {"clean": self.host_clean, "error": self.host_error},
            "host_config": None if self.host_config is None else self.host_config.report(),
            "managed_births": None if self.managed_births is None else self.managed_births.report(),
        }


ShellRunner = Callable[[str, bytes], tuple[int, bytes]]


class Ops:
    """Run shell on the target: locally, or over `ssh -o BatchMode=yes <ssh_target>`.

    `runner` replaces the shell transport; `home` states the target user's home when the caller
    already knows it, instead of asking the account database on the target.
    """

    def __init__(
        self,
        target: FleetHostTarget,
        ssh_config: str | None = None,
        runner: ShellRunner | None = None,
        home: str | None = None,
    ) -> None:
        self.runner = runner
        self.home = home
        self.prefix: list[str] = []
        if target.ssh_target is not None:
            cfg = ["-F", ssh_config] if ssh_config else []
            self.prefix = ["ssh", *cfg, "-o", "BatchMode=yes", target.ssh_target]

    def sh(self, script: str, stdin: bytes = b"") -> tuple[int, bytes]:
        if self.runner is not None:
            return self.runner(script, stdin)
        argv = (
            [*self.prefix, f"sh -c {shlex.quote(script)}"] if self.prefix else ["sh", "-c", script]
        )
        done = subprocess.run(argv, input=stdin, capture_output=True, check=False)  # noqa: S603
        return done.returncode, done.stdout

    def user_home(self) -> str:
        if self.home is not None:
            return self.home
        if not self.prefix and self.runner is None:
            return pwd.getpwuid(os.getuid()).pw_dir
        script = "python3 -c 'import os,pwd;print(pwd.getpwuid(os.getuid()).pw_dir,end=\"\")'"
        return self.sh(script)[1].decode()

    def read(self, path: str) -> bytes | None:
        rc, out = self.sh(f"cat {shlex.quote(path)}")
        return out if rc == 0 else None

    def ls(self, directory: str) -> list[str]:
        return self.sh(f"ls -1 {shlex.quote(directory)}")[1].decode().split()

    def write(self, path: str, data: bytes) -> None:
        q = shlex.quote(path)
        rc, _ = self.sh(f'mkdir -p "$(dirname {q})" && cat > {q}', data)
        if rc != 0:
            raise RuntimeError(f"write failed: {path}")

    def require(self, script: str, what: str) -> None:
        rc, out = self.sh(f"{{ {script}\n}} 2>&1")
        if rc != 0:
            raise RuntimeError(f"{what} failed (rc={rc}): {out.decode(errors='replace')[-400:]}")


def extract_daemon_args(prog: Sequence[str]) -> list[str]:
    """Daemon arguments from a legacy `-c` bootstrap, a `node_entry` `--` form or `-m <mod>`."""
    if "-c" in prog:
        return list(prog[prog.index("-c") + 3 :])
    if "--" in prog:
        return list(prog[prog.index("--") + 1 :])
    if "-m" in prog:
        return list(prog[prog.index("-m") + 2 :])
    return []


def unit_args(kind: str, prog: Sequence[str]) -> list[str]:
    """Daemon arguments of a legacy or canonical plist; a binary unit's own argv when it has no wrapper."""
    wrapped = extract_daemon_args(prog)
    if kind in BINARY_KINDS and "--" not in prog:
        return list(prog)
    return wrapped


def match_sidecar(filename: str, node: str) -> tuple[str, bool] | None:
    """`(kind, is_legacy)` for exactly the managed sidecar plists; anything else is untouchable."""
    for kind in SIDECAR_MODULES:
        if filename == f"io.meiva.host.{node}.sidecar.{kind}.plist":
            return kind, False
        if filename == f"io.meiva.metaharness.sidecar.{kind}.plist":
            return kind, True
    return None


def _load(raw: bytes) -> dict[str, object]:
    loaded: object = plistlib.loads(raw)  # pyright: ignore[reportAny]
    if not isinstance(loaded, dict):
        raise TypeError("plist root is not a dict")
    return {str(k): v for k, v in loaded.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def _strs(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def _env_of(plist: dict[str, object]) -> dict[str, str]:
    env = plist.get("EnvironmentVariables")
    return {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


# `MEIVA_CONFIG_FETCH` is the retired fetch opt-out that units rendered before its removal still
# carry; it is stripped so a re-rendered unit does not inherit it.
_STRIPPED_ENV: Final[frozenset[str]] = frozenset({"HOME", "PATH", "MEIVA_CONFIG_FETCH"})


def _discover(
    ops: Ops, agents: str, node: str, *, skip: frozenset[str] = frozenset()
) -> dict[str, dict[str, dict[str, object]]]:
    found: dict[str, dict[str, dict[str, object]]] = {}
    for filename in ops.ls(agents):
        hit = match_sidecar(filename, node)
        if hit is not None and hit[0] in skip:
            hit = None
        raw = ops.read(f"{agents}/{filename}") if hit else None
        if hit is not None and raw is not None:
            found.setdefault(hit[0], {})["legacy" if hit[1] else "canonical"] = _load(raw)
    return found


def _plan_sidecar(
    target: FleetHostTarget, home: Path, kind: str, variants: dict[str, dict[str, object]]
) -> SidecarPlan:
    node, host_home = target.node_name or target.name, Path(target.host_home)
    old = variants.get("canonical") or variants["legacy"]
    env = {k: v for k, v in _env_of(old).items() if k not in _STRIPPED_ENV}
    env["PYTHONPATH"] = str(host_home / "current")
    args = unit_args(kind, _strs(old.get("ProgramArguments")))
    kept_cwd = old.get("WorkingDirectory") if kind in BINARY_KINDS else None
    rendered = render_sidecar_plist(
        host_home=host_home,
        user_home=home,
        entry_script=host_home / "bin" / "node_entry.py",
        python_bin=Path(target.python_bin),
        node_name=node,
        kind=kind,
        daemon_args=args,
        extra_path=target.extra_path,
        extra_env=env,
        working_directory=Path(kept_cwd) if isinstance(kept_cwd, str) else None,
    )
    retire = (f"io.meiva.metaharness.sidecar.{kind}.plist",) if "legacy" in variants else ()
    label = f"io.meiva.host.{node}.sidecar.{kind}"
    changed = bool(retire) or _load(rendered) != old
    return SidecarPlan(kind, label, tuple(args), retire, changed, rendered)


def _plan_web(ops: Ops, target: FleetHostTarget, agents: str) -> bytes | None:
    raw = ops.read(f"{agents}/{target.web_label}.plist") if target.web_label else None
    if raw is None:
        return None
    web = _load(raw)
    if web.get("WorkingDirectory") == target.host_home:
        return None
    web["WorkingDirectory"] = target.host_home
    return plistlib.dumps(web, fmt=plistlib.FMT_XML, sort_keys=False)


def _check_host(ops: Ops, target: FleetHostTarget, agents: str) -> tuple[bool | None, str | None]:
    raw = ops.read(f"{agents}/{target.host_label}.plist")
    if raw is None:
        return None, None
    try:
        validate_clean_plist(raw)
    except ValueError as exc:
        return False, str(exc)
    return True, None


def _new_sidecar(
    ops: Ops,
    target: FleetHostTarget,
    home: Path,
    kind: str,
    services: FleetServices,
) -> SidecarPlan:
    """A wanted sidecar the host has no plist for: rendered from the fleet config, or blocked."""
    node, host_home = target.node_name or target.name, Path(target.host_home)
    recipe = recipe_for(
        kind,
        node,
        host_home,
        services,
        station=services.lgtm_host == target.name,
        probe=shell_probe(lambda cmd: ops.sh(cmd)[0]),
    )
    env = {**recipe.env, "PYTHONPATH": str(host_home / "current")}
    rendered = render_sidecar_plist(
        host_home=host_home,
        user_home=home,
        entry_script=host_home / "bin" / "node_entry.py",
        python_bin=Path(target.python_bin),
        node_name=node,
        kind=kind,
        daemon_args=recipe.args,
        extra_path=target.extra_path,
        extra_env=env,
        working_directory=recipe.working_directory,
    )
    blocked = f"missing on the host: {', '.join(recipe.missing)}" if recipe.missing else None
    return SidecarPlan(
        kind=kind,
        new_label=f"io.meiva.host.{node}.sidecar.{kind}",
        daemon_args=recipe.args,
        retire=(),
        changed=True,
        rendered=rendered,
        blocked=blocked,
    )


def plan_target(
    ops: Ops, target: FleetHostTarget, services: FleetServices | None = None
) -> TargetPlan:
    services = FleetServices() if services is None else services
    home = Path(ops.user_home())
    agents = f"{home}/Library/LaunchAgents"
    # Without a fleet `services` block the binary units (LGTM, collector) are not ours to touch:
    # their legacy plists are neither discovered, retired nor re-rendered.
    skip: frozenset[str] = frozenset() if services.enabled else frozenset(BINARY_KINDS)
    found = _discover(ops, agents, target.node_name or target.name, skip=skip)
    refusal = lgtm_refusal(services, target.name, set(found))
    planned = {k: _plan_sidecar(target, home, k, v) for k, v in found.items()}
    if refusal is not None:
        planned = {
            k: replace(p, blocked=refusal) if k in LGTM_KINDS else p for k, p in planned.items()
        }
    wanted = wanted_kinds(services, target.name) if services.enabled else ()
    for kind in wanted:
        if kind not in planned:
            planned[kind] = _new_sidecar(ops, target, home, kind, services)
    sidecars = tuple(planned[k] for k in sorted(planned))
    clean, error = _check_host(ops, target, agents)
    web = _plan_web(ops, target, agents)
    config, managed = plan_config_files(ops.read, target.host_home)
    return TargetPlan(target.name, sidecars, target.web_label, web, clean, error, config, managed)


def _local_run(
    args: Sequence[str], env: dict[str, str] | None, /, *, cwd: Path | None = None
) -> tuple[int, str]:
    done = subprocess.run(list(args), env=env, cwd=cwd, capture_output=True, text=True, check=False)  # noqa: S603
    return done.returncode, done.stdout + done.stderr


def resolve_release(repo: Path, ref: str) -> tuple[str, str, ReleaseRecord]:
    sha = _local_run(["git", "-C", str(repo), "rev-parse", ref], None)[1].strip()
    stamp = _local_run(["git", "-C", str(repo), "show", "-s", "--format=%cI", sha], None)[1].strip()
    committed = datetime.fromisoformat(stamp).astimezone(UTC).isoformat()
    record = ReleaseRecord(
        commit=sha, code_version=first_parent_count(repo, sha), committed_at=committed
    )
    return sha, f"rel-{sha[:10]}", record


def _stage(ops: Ops, plan: TargetPlan, stage: str, bundle: Path) -> dict[str, bytes]:
    ops.write(f"{stage}/{bundle.name}", bundle.read_bytes())
    for entry in ("node_entry.py", "web_entry.py"):
        ops.write(f"{stage}/{entry}", (_HERE / entry).read_bytes())
    installs = {f"{c.new_label}.plist": c.rendered for c in plan.sidecars if c.changed}
    if plan.web_label and plan.web_rendered is not None:
        installs[f"{plan.web_label}.plist"] = plan.web_rendered
    for name, data in installs.items():
        ops.write(f"{stage}/plists/{name}", data)
    for config in (plan.host_config, plan.managed_births):
        if config is not None and config.rendered is not None:
            write_private(ops, f"{stage}/{config.name}", config.rendered)
    return installs


def drain_host(ops: Ops, target: FleetHostTarget, release: str) -> int:
    """Quiesce the running host and wait for its turns; fail closed on any undefined outcome."""
    q, wait = shlex.quote, target.drain_timeout_s
    py = f"PYTHONPATH={q(release)} {release}/.venv/bin/python"
    rc, out = ops.sh(f"cd {q(release)} && {py} -c {q(_DRAIN_PY)} {q(target.host_home)} {wait} 2>&1")
    if rc in _DRAIN_PROCEED:
        return rc
    no_route = "host has running turns and no quiesce route"
    reason = no_route if rc == 6 else f"drain did not reach a defined outcome (exit {rc})"
    raise RuntimeError(f"{reason}; nothing was changed: " + out.decode(errors="replace")[-400:])


def _build_release(ops: Ops, target: FleetHostTarget, stage: str, rid: str) -> None:
    q, h = shlex.quote, target.host_home
    release, py = f"{h}/releases/{rid}", shlex.quote(target.python_bin)
    ops.require(
        _MATERIALIZE_SH.format(home=q(h), rid=q(rid), ref=q(release_ref(rid)), stage=q(stage)),
        "materialize",
    )
    bins = ":".join(str(Path(b).parent) for b in (target.node_bin, target.uv_bin, target.pnpm_bin))
    env = f"PATH={q(bins)}:{q(target.extra_path)} PYTHONPATH={q(release)}"
    gateway = f"MEIVA_NODE_GATEWAY_URL=http://127.0.0.1:{target.browser_port}"
    preflight = "import base.config, services.agent_runner.agent_host.invocation.host_runtime"
    venv = f"{release}/.venv"
    bare = f'env -i HOME="$HOME" PATH=/usr/bin:/bin {py} -I'
    steps = (
        (
            "entrypoint preflight",
            f"{bare} {q(stage)}/node_entry.py --help >/dev/null && "
            f"{bare} {q(stage)}/web_entry.py --help >/dev/null",
        ),
        (
            "venv",
            f"{env} UV_PROJECT_ENVIRONMENT={q(venv)} nice -n 10 {q(target.uv_bin)} sync --frozen "
            f"--no-install-project --no-dev --compile-bytecode --python {py}",
        ),
        (
            "web pools",
            f"{env} {gateway} .venv/bin/python -c {q(_POOLS_PY)} {q(h)} {q(release)} "
            f"{q(target.pnpm_bin)} {q(target.node_bin)} {target.browser_port} {q(target.extra_path)}",
        ),
        (
            "backend preflight",
            f"MEIVA_HOME={q(h)} PYTHONPATH={q(release)} .venv/bin/python -c {q(preflight)}",
        ),
        ("bytecode", _COMPILE_SOURCE_SH),
    )
    for what, cmd in steps:
        ops.require(f"cd {q(release)} && {cmd}", what)
    ops.write(f"{release}/bin/meiva", LAUNCHER.encode())
    ops.require(f"chmod 755 {q(release)}/bin/meiva", "meiva entry")


def cutover_script(
    target: FleetHostTarget,
    plan: TargetPlan,
    installs: Sequence[str],
    agents: str,
    sha: str,
    rid: str,
    user_home: str,
) -> str:
    q, h = shlex.quote, target.host_home
    retired = [name for c in plan.sidecars for name in c.retire]
    reloads = [c.new_label for c in plan.sidecars] + ([plan.web_label] if plan.web_label else [])
    return _CUTOVER_SH.format(
        **config_shell_args((plan.host_config, plan.managed_births)),
        home=q(h),
        user_home=q(user_home),
        rid=q(rid),
        stage=q(f"{h}/state/deploy-staging/cutover-{rid}"),
        agents=q(agents),
        backup_files=" ".join(q(n) for n in [*installs, *retired]),
        retired_files=" ".join(q(n) for n in retired),
        install_files=" ".join(q(n) for n in installs),
        install_labels=" ".join(n.removesuffix(".plist") for n in installs),
        reload_labels=" ".join(q(n) for n in reloads),
        host_label=q(target.host_label),
        tries=max(1, int(target.health_timeout_s / 2)),
        sidecar_port=SIDECAR_HEALTH_PORT,
        browser_port=target.browser_port,
        web_check=(
            ""
            if target.web_label is None
            else "  && [ \"$(curl -s -o /dev/null -w '%{http_code}' "
            f'http://127.0.0.1:{target.web_port}/login)" = 200 ] \\\n'
        ),
        sha=q(sha),
    )


def apply_target(
    ops: Ops,
    target: FleetHostTarget,
    plan: TargetPlan,
    *,
    sha: str,
    rid: str,
    bundle: Path,
    detached_local: bool,
    cluster_token: str | None = None,
) -> dict[str, object]:
    if blocked := [f"{c.kind}: {c.blocked}" for c in plan.sidecars if c.blocked]:
        raise RuntimeError("sidecars blocked; nothing was changed: " + "; ".join(blocked))
    h, stage = target.host_home, f"{target.host_home}/state/deploy-staging/cutover-{rid}"
    installs = _stage(ops, plan, stage, bundle)
    _build_release(ops, target, stage, rid)
    drain_code = drain_host(ops, target, f"{target.host_home}/releases/{rid}")
    token_path = None if plan.host_config is None else plan.host_config.token_path
    if token_path is not None:
        if cluster_token is None:
            raise RuntimeError("target has a peer section but no cluster token was provisioned")
        write_private(ops, token_path, cluster_token.encode("ascii"))
    user_home = ops.user_home()
    agents = f"{user_home}/Library/LaunchAgents"
    script_path = f"{stage}/cutover.sh"
    script = cutover_script(target, plan, list(installs), agents, sha, rid, user_home)
    ops.write(script_path, script.encode())
    outcome = f"{h}/state/deploy-runs/cutover-{rid}.json"
    if detached_local and target.ssh_target is None:
        _ = subprocess.Popen(  # noqa: S603
            ["sh", script_path],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"detached": True, "outcome_path": outcome, "drain_exit": drain_code}
    rc, _out = ops.sh(f"sh {shlex.quote(script_path)}")
    raw = ops.read(outcome)
    return {
        "detached": False,
        "ok": rc == 0,
        "drain_exit": drain_code,
        "outcome": raw.decode() if raw else None,
    }


def run_cutover(
    targets: Sequence[FleetHostTarget],
    repo: Path,
    ref: str,
    *,
    apply: bool,
    ssh_config: str | None = None,
    detached_local: bool = False,
    ops_factory: Callable[[FleetHostTarget, str | None], Ops] = Ops,
    services: FleetServices | None = None,
    token_peers: Sequence[FleetHostTarget] = (),
) -> dict[str, object]:
    """`token_peers` are further cluster hosts whose held cluster token must be reused."""
    sha, rid, record = resolve_release(repo, ref)
    bundle = _stage_bundle(repo, sha, rid, record) if apply else None
    planned = {t.name: _planned(t, ops_factory(t, ssh_config), services) for t in targets}
    token = _token_for(planned, token_peers, ops_factory, ssh_config) if apply else None

    def one(target: FleetHostTarget) -> dict[str, object]:
        ops, plan = planned[target.name]
        row = plan.report()
        if bundle is not None:
            row["apply"] = apply_target(
                ops,
                target,
                plan,
                sha=sha,
                rid=rid,
                bundle=bundle,
                detached_local=detached_local,
                cluster_token=token,
            )
        return row

    done: dict[str, dict[str, object]] = {}
    remote = [t for t in targets if t.ssh_target is not None]
    if apply and len(targets) > 1 and remote:
        with ThreadPoolExecutor(max_workers=len(remote)) as pool:
            futures = {t.name: pool.submit(one, t) for t in remote}
            done = {name: fut.result() for name, fut in futures.items()}
    rows = [done[t.name] if t.name in done else one(t) for t in targets]
    return {"mode": "apply" if apply else "dry-run", "sha": sha, "release_id": rid, "targets": rows}


def _stage_bundle(repo: Path, sha: str, rid: str, record: ReleaseRecord) -> Path:
    out_dir = Path(tempfile.mkdtemp(prefix="cutover-"))
    staged = stage_controller_git_bundles(
        repo,
        out_dir,
        release_id=rid,
        commit_sha=sha,
        release_record=record,
        base_release_id=None,
        out_dir=out_dir,
        run=_local_run,
    )
    return staged.full.path


def _token_for(
    planned: Mapping[str, tuple[Ops, TargetPlan]],
    token_peers: Sequence[FleetHostTarget],
    ops_factory: Callable[[FleetHostTarget, str | None], Ops],
    ssh_config: str | None,
) -> str:
    configs = [(ops, plan.host_config) for ops, plan in planned.values()]
    for peer in (t for t in token_peers if t.name not in planned):
        peer_ops = ops_factory(peer, ssh_config)
        configs.append((peer_ops, plan_config_files(peer_ops.read, peer.host_home)[0]))
    return _provision_token(configs)


def _planned(
    target: FleetHostTarget, ops: Ops, services: FleetServices | None
) -> tuple[Ops, TargetPlan]:
    return ops, plan_target(ops, target, services)


def _provision_token(configs: Iterable[tuple[Ops, HostConfigPlan | None]]) -> str:
    """The cluster token the targets and the other fleet hosts already hold, or a new one."""
    return choose_cluster_token(
        (
            read_held_token(ops, config.token_path)
            for ops, config in configs
            if config is not None and config.token_path is not None
        ),
        lambda: secrets.token_urlsafe(32),
    )


class _Args(argparse.Namespace):
    config: Path
    repo: Path
    ref: str
    targets: str | None
    ssh_config: str | None
    apply: bool
    detached_local: bool


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--repo", type=Path, required=True)
    _ = parser.add_argument("--ref", default="HEAD")
    _ = parser.add_argument("--targets")
    _ = parser.add_argument("--ssh-config")
    mode = parser.add_mutually_exclusive_group()
    _ = mode.add_argument("--apply", action="store_true")
    _ = mode.add_argument("--dry-run", dest="apply", action="store_false")
    _ = parser.add_argument("--detached-local", action="store_true")
    args = parser.parse_args(list(argv), namespace=_Args())
    fleet = load_fleet_config(args.config.expanduser())
    hosts = fleet.hosts
    names = args.targets.split(",") if args.targets else list(hosts)
    if unknown := [n for n in names if n not in hosts]:
        parser.error(f"unknown targets: {', '.join(unknown)}")
    report = run_cutover(
        [hosts[n] for n in names],
        args.repo,
        args.ref,
        apply=args.apply,
        ssh_config=args.ssh_config,
        detached_local=args.detached_local,
        services=fleet.services,
        token_peers=list(hosts.values()),
    )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
