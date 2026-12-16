from __future__ import annotations

import math
import shlex
from pathlib import Path
from typing import Final

from services.agent_runner.host_deploy import LAUNCHD_SIGTERM_RESTART_SH

from .fleet_config import (
    ComponentRolloutResult,
    FleetHostTarget,
    HostRolloutResult,
    Runner,
    skipped_web,
)

_SSH_PREFIX: Final[tuple[str, ...]] = (
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
)
_SMOKE_IMPORT_CODE: Final[str] = (
    "import base.config, services.agent_runner.agent_host.invocation.host_runtime"
)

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
        restart_funcs=LAUNCHD_SIGTERM_RESTART_SH,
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


def deploy_ssh_host(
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
        web_res = skipped_web("web_label is not configured")
    elif backend_res is not None and not backend_res.ok:
        web_res = skipped_web("Skipped because backend rollout failed")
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
