from __future__ import annotations

import json
import math
import re
import shlex
import subprocess
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from .contracts import Clock
from .launchd import LAUNCHD_GRACEFUL_RESTART_SH

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/@-]+$")
_DEFAULT_EXTRA_PATH: Final[str] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
_SSH_PREFIX: Final[tuple[str, ...]] = (
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
)
_REQUIRED_STR_KEYS: Final[tuple[str, ...]] = (
    "host_home",
    "python_bin",
    "uv_bin",
    "node_bin",
    "pnpm_bin",
    "host_label",
)
_ALLOWED_HOST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "name",
        "ssh_target",
        "web_label",
        "browser_port",
        "web_port",
        "health_timeout_s",
        "web_health_timeout_s",
        "backup_host_db",
        "extra_path",
        *_REQUIRED_STR_KEYS,
    }
)
_SMOKE_IMPORT_CODE: Final[str] = (
    "import base.config, services.agent_runner.agent_host.invocation.owner_runtime"
)


class Runner(Protocol):
    def __call__(
        self, argv: Sequence[str], stdin: bytes | None = None, /
    ) -> tuple[int, str, str]: ...


ArchiveBuilder = Callable[[Path, str, str | None], bytes]


@dataclass(frozen=True, slots=True)
class FleetHostTarget:
    name: str
    ssh_target: str | None
    host_home: str
    python_bin: str
    uv_bin: str
    node_bin: str
    pnpm_bin: str
    host_label: str
    web_label: str | None
    browser_port: int = 8280
    web_port: int = 8290
    health_timeout_s: float = 30.0
    web_health_timeout_s: float = 30.0
    backup_host_db: bool = True
    extra_path: str = _DEFAULT_EXTRA_PATH


@dataclass(frozen=True, slots=True)
class FleetConfig:
    hosts: dict[str, FleetHostTarget]


@dataclass(frozen=True, slots=True)
class ComponentRolloutResult:
    component: str
    status: str
    ok: bool
    release_id: str | None = None
    previous_target: str | None = None
    rolled_back: bool = False
    message: str = ""


@dataclass(frozen=True, slots=True)
class HostRolloutResult:
    name: str
    ssh_target: str | None
    ok: bool
    backend: ComponentRolloutResult | None = None
    web: ComponentRolloutResult | None = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class FleetRolloutResult:
    ref: str
    sha: str
    release_id: str
    dry_run: bool
    ok: bool
    hosts: tuple[HostRolloutResult, ...]
    message: str = ""


def default_runner(argv: Sequence[str], stdin: bytes | None = None) -> tuple[int, str, str]:
    completed = subprocess.run(list(argv), input=stdin, capture_output=True, check=False)  # noqa: S603
    stdout = completed.stdout.decode("utf-8", errors="replace") if completed.stdout else ""
    stderr = completed.stderr.decode("utf-8", errors="replace") if completed.stderr else ""
    return completed.returncode, stdout, stderr


def default_archive_builder(repo_path: Path, sha: str, subpath: str | None = None) -> bytes:
    cmd = ["git", "-C", str(repo_path), "archive", sha]
    if subpath is not None:
        cmd.extend(["--", subpath])
    completed = subprocess.run(cmd, capture_output=True, check=False)  # noqa: S603
    if completed.returncode != 0:
        err = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git archive failed for {sha}: {err}")
    return completed.stdout


def _require_non_empty_str(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    stripped = value.strip()
    if not stripped or "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"{field} must be a non-empty single-line string")
    return stripped


def _opt_str(value: object, *, field: str) -> str | None:
    return None if value is None else _require_non_empty_str(value, field=field)


def _require_port(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be an integer port")
    if not (1 <= value <= 65535):
        raise ValueError(f"{field} must be in 1..65535, got {value}")
    return value


def _require_positive_timeout(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field} must be a positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f"{field} must be finite and > 0, got {value}")
    return number


def _require_bool(value: object, *, field: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{field} must be a boolean")
    return value


def _parse_host_target(host_key: str, raw: object) -> FleetHostTarget:
    if not is_object_dict(raw):
        raise ValueError(f"hosts[{host_key!r}] must be a JSON object")
    if unknown := sorted(set(raw) - _ALLOWED_HOST_KEYS):
        raise ValueError(f"Unknown keys in hosts[{host_key!r}]: {', '.join(unknown)}")
    for req_key in _REQUIRED_STR_KEYS:
        if req_key not in raw:
            raise ValueError(f"hosts[{host_key!r}] missing required key {req_key!r}")

    prefix = f"hosts[{host_key!r}]"
    if (declared_name := raw.get("name")) is not None and (
        parsed := _require_non_empty_str(declared_name, field=f"{prefix}.name")
    ) != host_key:
        raise ValueError(f"{prefix}.name ({parsed!r}) must match host key {host_key!r}")

    ssh_target = _opt_str(raw.get("ssh_target"), field=f"{prefix}.ssh_target")
    if ssh_target is not None and not _SAFE_TOKEN_RE.fullmatch(ssh_target):
        raise ValueError(f"{prefix}.ssh_target contains unsafe characters")

    def req(key: str) -> str:
        return _require_non_empty_str(raw[key], field=f"{prefix}.{key}")

    def _opt(key: str) -> str | None:
        return _opt_str(raw.get(key), field=f"{prefix}.{key}")

    def _port(key: str, default: int) -> int:
        return _require_port(raw.get(key, default), field=f"{prefix}.{key}")

    def _timeout(key: str) -> float:
        return _require_positive_timeout(raw.get(key, 30.0), field=f"{prefix}.{key}")

    return FleetHostTarget(
        name=host_key,
        ssh_target=ssh_target,
        host_home=req("host_home"),
        python_bin=req("python_bin"),
        uv_bin=req("uv_bin"),
        node_bin=req("node_bin"),
        pnpm_bin=req("pnpm_bin"),
        host_label=req("host_label"),
        web_label=_opt("web_label"),
        browser_port=_port("browser_port", 8280),
        web_port=_port("web_port", 8290),
        health_timeout_s=_timeout("health_timeout_s"),
        web_health_timeout_s=_timeout("web_health_timeout_s"),
        backup_host_db=_require_bool(
            raw.get("backup_host_db", True), field=f"{prefix}.backup_host_db"
        ),
        extra_path=_require_non_empty_str(
            raw.get("extra_path", _DEFAULT_EXTRA_PATH), field=f"{prefix}.extra_path"
        ),
    )


def load_fleet_config(path: Path) -> FleetConfig:
    doc = object_of(json.loads, path.read_text(encoding="utf-8"))
    if not is_object_dict(doc):
        raise ValueError("Fleet config must be a JSON object")
    if unknown_top := sorted(set(doc) - {"hosts"}):
        raise ValueError(f"Unknown top-level fleet config keys: {', '.join(unknown_top)}")
    raw_hosts = doc.get("hosts")
    if not is_object_dict(raw_hosts) or not raw_hosts:
        raise ValueError("Fleet config 'hosts' must be a non-empty JSON object")

    hosts: dict[str, FleetHostTarget] = {}
    for raw_key, raw_entry in raw_hosts.items():
        host_key = _require_non_empty_str(raw_key, field="host key")
        if any(ch.isspace() for ch in host_key):
            raise ValueError(f"Host key must not contain whitespace: {host_key!r}")
        hosts[host_key] = _parse_host_target(host_key, raw_entry)
    return FleetConfig(hosts=hosts)


def _host_argv(ssh_target: str | None, *remote_args: str) -> list[str]:
    if ssh_target is None or ssh_target == "local":
        return ["bash", *remote_args]
    return [*_SSH_PREFIX, ssh_target, "bash", *remote_args]


def _extract_command(target: FleetHostTarget, release_id: str, *, web: bool = False) -> str:
    dest = (
        f"{target.host_home}/web/releases/{release_id}"
        if web
        else f"{target.host_home}/releases/{release_id}/source"
    )
    q_dest = shlex.quote(dest)
    strip = "--strip-components=2 " if web else ""
    return f"rm -rf {q_dest} && mkdir -p {q_dest} && tar -xf - {strip}-C {q_dest}"


_ROLLOUT_SH: Final[str] = """\
set -euo pipefail
HOST_HOME={host_home}; RELEASE_ID={release_id}; BROWSER_PORT={browser_port}; HEALTH_TIMEOUT_S={timeout_s}
export PATH={path_prefix}:"${{PATH:-/usr/bin:/bin}}"
PREV_TARGET=""
if [ -L "{link_dir}/current" ]; then PREV_TARGET="$(readlink "{link_dir}/current")"; fi
{build_block}
if [ -n "$PREV_TARGET" ] && [ "$PREV_TARGET" != "{release_var}" ]; then ln -sfn "$PREV_TARGET" "{link_dir}/previous"; fi
ln -sfn "{release_var}" "{link_dir}/current"
UID_NUM="$(id -u)"
TARGET_SVC="gui/${{UID_NUM}}/{label_var}"
{restart_funcs}
healthy=0
if graceful_restart_service "$TARGET_SVC" "${{GRACEFUL_TIMEOUT_S:-30}}"; then
  deadline=$(( $(date +%s) + HEALTH_TIMEOUT_S ))
  while :; do
    code="$(curl -sS -o /dev/null -w "%{{http_code}}" --max-time 2 "{probe_url}" || true)"
    [ "$code" = "200" ] && healthy=1 && break
    [ "$(date +%s)" -ge "$deadline" ] && break
    sleep 0.5
  done
fi
if [ "$healthy" != "1" ]; then
  if [ -n "$PREV_TARGET" ]; then
    ln -sfn "$PREV_TARGET" "{link_dir}/current" && graceful_restart_service "$TARGET_SVC" "${{GRACEFUL_TIMEOUT_S:-30}}" || true
    echo "MEIVA_DEPLOY_ROLLED_BACK:$PREV_TARGET" >&2
  else
    echo "MEIVA_DEPLOY_FAILED_NO_PREVIOUS" >&2
  fi
  exit 1
fi
echo "MEIVA_DEPLOY_OK:$PREV_TARGET"
"""

_BACKEND_BUILD_SH: Final[str] = """\
RELEASE_DIR="$HOST_HOME/releases/$RELEASE_ID"; SOURCE_DIR="$RELEASE_DIR/source"
PYTHON_BIN={python_bin}; UV_BIN={uv_bin}; HOST_LABEL={host_label}; BACKUP_HOST_DB={backup_flag}
unset VIRTUAL_ENV || true
(cd "$SOURCE_DIR" && "$UV_BIN" sync --frozen --no-dev --python "$PYTHON_BIN")
ln -sfn "source/.venv" "$RELEASE_DIR/.venv"
tmp_meiva_home="$(mktemp -d)"
trap 'rm -rf "$tmp_meiva_home"' EXIT
MEIVA_HOME="$tmp_meiva_home" MEIVA_CONFIG_FETCH=skip PYTHONPATH="$SOURCE_DIR" "$RELEASE_DIR/.venv/bin/python" -c {smoke_code}
if [ "$BACKUP_HOST_DB" = "1" ] && [ -f "$HOST_HOME/state/host.db" ]; then
  sqlite3 "$HOST_HOME/state/host.db" ".backup '$HOST_HOME/state/host.db.bak-pre-$RELEASE_ID'"
fi"""

_WEB_BUILD_SH: Final[str] = """\
WEB_RELEASE_DIR="$HOST_HOME/web/releases/$RELEASE_ID"
PNPM_BIN={pnpm_bin}; WEB_LABEL={web_label}; WEB_PORT={web_port}
export NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 MEIVA_NODE_CHAT=1
export MEIVA_NODE_GATEWAY_URL="http://127.0.0.1:${{BROWSER_PORT}}"
(cd "$WEB_RELEASE_DIR" && "$PNPM_BIN" install --frozen-lockfile && "$PNPM_BIN" build)
test -s "$WEB_RELEASE_DIR/.next/BUILD_ID"
"""


def _render_rollout_script(
    target: FleetHostTarget, release_id: str, *, web_label: str | None = None
) -> str:
    if web_label is None:
        build_block = _BACKEND_BUILD_SH.format(
            python_bin=shlex.quote(target.python_bin),
            uv_bin=shlex.quote(target.uv_bin),
            host_label=shlex.quote(target.host_label),
            backup_flag="1" if target.backup_host_db else "0",
            smoke_code=shlex.quote(_SMOKE_IMPORT_CODE),
        )
        timeout_val, path_val = target.health_timeout_s, target.extra_path
        link_dir, release_var, label_var, probe_url = (
            "$HOST_HOME",
            "$RELEASE_DIR",
            "${HOST_LABEL}",
            "http://127.0.0.1:${BROWSER_PORT}/healthz",
        )
    else:
        build_block = _WEB_BUILD_SH.format(
            pnpm_bin=shlex.quote(target.pnpm_bin),
            web_label=shlex.quote(web_label),
            web_port=target.web_port,
        )
        timeout_val = target.web_health_timeout_s
        path_val = (
            f"{Path(target.node_bin).parent}:{Path(target.pnpm_bin).parent}:{target.extra_path}"
        )
        link_dir, release_var, label_var, probe_url = (
            "$HOST_HOME/web",
            "$WEB_RELEASE_DIR",
            "${WEB_LABEL}",
            "http://127.0.0.1:${WEB_PORT}/",
        )
    return _ROLLOUT_SH.format(
        host_home=shlex.quote(target.host_home),
        release_id=shlex.quote(release_id),
        browser_port=target.browser_port,
        timeout_s=max(1, math.ceil(timeout_val)),
        path_prefix=shlex.quote(path_val),
        link_dir=link_dir,
        release_var=release_var,
        label_var=label_var,
        probe_url=probe_url,
        build_block=build_block,
        restart_funcs=LAUNCHD_GRACEFUL_RESTART_SH,
    )


def _extract_marker_value(output: str, prefix: str) -> str | None:
    for line in reversed(output.splitlines()):
        if line.startswith(prefix):
            value = line[len(prefix) :].strip()
            return value or None
    return None


def _run_component_rollout(
    *,
    component: str,
    target: FleetHostTarget,
    release_id: str,
    archive_bytes: bytes,
    extract_cmd: str,
    rollout_script: str,
    runner: Runner,
) -> ComponentRolloutResult:
    ext_cmd = extract_cmd if target.ssh_target in (None, "local") else shlex.quote(extract_cmd)
    ext_rc, ext_out, ext_err = runner(_host_argv(target.ssh_target, "-c", ext_cmd), archive_bytes)
    if ext_rc != 0:
        detail = ext_err.strip() or ext_out.strip() or f"exit={ext_rc}"
        return ComponentRolloutResult(
            component,
            "failed",
            ok=False,
            release_id=release_id,
            message=f"Archive extract failed: {detail}",
        )

    rc, out, err = runner(_host_argv(target.ssh_target, "-s"), rollout_script.encode("utf-8"))
    if rc == 0:
        return ComponentRolloutResult(
            component,
            "active",
            ok=True,
            release_id=release_id,
            previous_target=_extract_marker_value(out, "MEIVA_DEPLOY_OK:"),
            message=f"Activated {component} {release_id}",
        )

    rolled_back = "MEIVA_DEPLOY_ROLLED_BACK:" in err
    detail = err.strip() or out.strip() or f"exit={rc}"
    return ComponentRolloutResult(
        component,
        "rolled_back" if rolled_back else "failed",
        ok=False,
        release_id=release_id,
        previous_target=_extract_marker_value(err, "MEIVA_DEPLOY_ROLLED_BACK:"),
        rolled_back=rolled_back,
        message=f"{component.capitalize()} rollout failed: {detail}",
    )


def _skipped_web(message: str) -> ComponentRolloutResult:
    return ComponentRolloutResult(component="web", status="skipped", ok=True, message=message)


def _deploy_single_host(
    target: FleetHostTarget,
    *,
    release_id: str,
    backend: bool,
    web: bool,
    backend_archive: bytes,
    web_archive: bytes,
    runner: Runner,
) -> HostRolloutResult:
    if backend:
        backend_res = _run_component_rollout(
            component="backend",
            target=target,
            release_id=release_id,
            archive_bytes=backend_archive,
            extract_cmd=_extract_command(target, release_id, web=False),
            rollout_script=_render_rollout_script(target, release_id),
            runner=runner,
        )
    else:
        backend_res = None
    if not web:
        web_res: ComponentRolloutResult | None = None
    elif target.web_label is None:
        web_res = _skipped_web("web_label is not configured")
    elif backend_res is not None and not backend_res.ok:
        web_res = _skipped_web("Skipped because backend rollout failed")
    else:
        web_res = _run_component_rollout(
            component="web",
            target=target,
            release_id=release_id,
            archive_bytes=web_archive,
            extract_cmd=_extract_command(target, release_id, web=True),
            rollout_script=_render_rollout_script(target, release_id, web_label=target.web_label),
            runner=runner,
        )

    host_ok = (backend_res.ok if backend_res is not None else True) and (
        web_res.ok if web_res is not None else True
    )
    return HostRolloutResult(
        target.name,
        target.ssh_target,
        host_ok,
        backend_res,
        web_res,
        "ok" if host_ok else "one or more components failed",
    )


def _plan_host(
    target: FleetHostTarget, *, release_id: str, backend: bool, web: bool
) -> HostRolloutResult:
    b_msg = f"Would deploy backend {release_id} to {target.host_home} ({target.host_label})"
    backend_res = (
        ComponentRolloutResult("backend", "planned", ok=True, release_id=release_id, message=b_msg)
        if backend
        else None
    )
    if not web:
        web_res = None
    elif target.web_label is None:
        web_res = _skipped_web("web_label is not configured")
    else:
        w_msg = f"Would deploy web {release_id} to {target.host_home}/web ({target.web_label})"
        web_res = ComponentRolloutResult(
            "web", "planned", ok=True, release_id=release_id, message=w_msg
        )
    return HostRolloutResult(
        target.name,
        target.ssh_target,
        ok=True,
        backend=backend_res,
        web=web_res,
        message="dry-run plan",
    )


def _select_validated_targets(
    config: FleetConfig, *, ref: str, target_names: Sequence[str] | None, backend: bool, web: bool
) -> tuple[str, list[FleetHostTarget]]:
    if not backend and not web:
        raise ValueError("At least one of backend or web must be enabled")
    if not config.hosts:
        raise ValueError("FleetConfig.hosts must not be empty")
    cleaned_ref = ref.strip()
    if not cleaned_ref:
        raise ValueError("ref must be non-empty")
    if target_names is None:
        return cleaned_ref, list(config.hosts.values())
    if not target_names:
        raise ValueError("target_names must not be empty when specified")
    if unknown := [name for name in target_names if name not in config.hosts]:
        raise ValueError(f"Unknown target host(s): {', '.join(unknown)}")
    return cleaned_ref, [config.hosts[name] for name in dict.fromkeys(target_names)]


def _resolve_git_sha(repo_path: Path, ref: str, runner: Runner) -> str:
    rc, out, err = runner(["git", "-C", str(repo_path), "rev-parse", ref], None)
    if rc != 0:
        detail = err.strip() or out.strip() or f"exit={rc}"
        raise RuntimeError(f"Failed to resolve git ref {ref!r}: {detail}")
    sha = out.strip()
    if not _HEX_SHA_RE.fullmatch(sha):
        raise ValueError(f"Expected 40-char hex SHA from git rev-parse {ref!r}, got {sha!r}")
    return sha.lower()


def deploy_fleet(
    config: FleetConfig,
    *,
    repo_path: Path,
    ref: str = "origin/main",
    target_names: Sequence[str] | None = None,
    backend: bool = True,
    web: bool = True,
    dry_run: bool = False,
    runner: Runner = default_runner,
    clock: Clock | None = None,
    archive_builder: ArchiveBuilder = default_archive_builder,
) -> FleetRolloutResult:
    cleaned_ref, selected = _select_validated_targets(
        config, ref=ref, target_names=target_names, backend=backend, web=web
    )
    if clock is not None:
        _ = clock()
    sha = _resolve_git_sha(repo_path, cleaned_ref, runner)
    release_id = f"rel-{sha[:10]}"

    if dry_run:
        planned = tuple(
            _plan_host(t, release_id=release_id, backend=backend, web=web) for t in selected
        )
        msg = f"Planned fleet rollout {release_id} for {len(planned)} host(s)"
        return FleetRolloutResult(
            cleaned_ref, sha, release_id, dry_run=True, ok=True, hosts=planned, message=msg
        )

    backend_archive = archive_builder(repo_path, sha, None) if backend else b""
    needs_web = web and any(target.web_label is not None for target in selected)
    web_archive = archive_builder(repo_path, sha, "ui/web") if needs_web else b""
    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        futures = [
            pool.submit(
                _deploy_single_host,
                target,
                release_id=release_id,
                backend=backend,
                web=web,
                backend_archive=backend_archive,
                web_archive=web_archive,
                runner=runner,
            )
            for target in selected
        ]
        host_results = tuple(f.result() for f in futures)

    all_ok = all(item.ok for item in host_results)
    summary = (
        f"Fleet rollout {release_id} succeeded on {len(host_results)} host(s)"
        if all_ok
        else f"Fleet rollout {release_id} failed on one or more host(s)"
    )
    return FleetRolloutResult(
        cleaned_ref, sha, release_id, dry_run=False, ok=all_ok, hosts=host_results, message=summary
    )
