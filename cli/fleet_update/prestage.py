# meiva:note
# Warm NEW's dependency caches and external harness CLIs while the cluster is still serving, so
# neither `switch` nor `meiva start` spends the outage downloading wheels, npm tarballs or agent
# harness binaries. Nothing inside `$S` or `$S/.venv` is mutated here.
# meiva:link cli/docs/fleet-update.md

from __future__ import annotations

import shlex

from .plan.host_commands import FRONTEND_STAGE, HOME
from .target_source import target_python

_PRESTAGE_PATHS = (
    "pyproject.toml uv.lock .python-version base cli ui/web/package.json ui/web/pnpm-lock.yaml"
)
# meiva:note
# Fetch warms a disposable virtual store with the isolated linker: pnpm cannot apply the
# target patches reliably while fetching into an empty hoisted tree. Application install
# still uses the target workspace configuration.
# meiva:note
# Avoid zsh special parameters: assigning to its path array also replaces PATH.
_PRESTAGE_OPTIONAL_PATHS = "ui/web/pnpm-workspace.yaml ui/web/scripts/patches"
_PRESTAGE_HARNESS_SCRIPT = """import os, subprocess
from datetime import UTC, datetime
from base.host.env.dotenv_file import read_env_aliases
from base.host.env.harness.convergence import CommandResult, converge_local_harness_clis

require_target_modules(
    "base.host.env.harness.catalog",
    "base.host.env.harness.convergence",
    "base.host.env.dotenv_file",
)
home = Path(os.environ["MEIVA_HOME"])
raw = read_env_aliases(home / ".env")
if raw.get("MEIVA_MACHINE_SERVE_AGENT_RUNNER", "").strip().lower() in ("1", "true", "yes", "on"):
    def _run(cmd: str, *, timeout: float, env: dict[str, str]) -> CommandResult:
        try:
            r = subprocess.run(["bash", "-c", cmd], timeout=timeout, capture_output=True, text=True, env=dict(env))
            return CommandResult(exit_code=r.returncode, stdout=r.stdout or "", stderr=r.stderr or "")
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else ""
            err = exc.stderr if isinstance(exc.stderr, str) else ""
            return CommandResult(exit_code=124, stdout=out, stderr=f"command timed out after {timeout}s: {err}")
    rep = converge_local_harness_clis(
        user_home=Path.home(),
        meiva_home=home,
        now=datetime.now(UTC),
        source="converge",
        base_env={**os.environ, **raw},
        run_shell=_run,
    )
    for item in rep.updated:
        print(f"prestage {item.cli}: {item.previous_version or 'unknown'} -> {item.installed_version}")
    if not rep.ok:
        raise SystemExit(
            "prestage external harness CLI convergence failed: "
            + "; ".join(f"{f.cli} ({f.detail})" for f in rep.failed)
        )
"""


_PREBUILD_FIXED_PATHS = (
    "ui/web/package.json ui/web/pnpm-lock.yaml ui/web/pnpm-workspace.yaml ui/web/scripts/patches "
    "uv.lock .python-version"
)


def _frontend_prebuild(quoted_new: str) -> str:
    return (
        f"W={FRONTEND_STAGE}\n"
        'git -C "$S" worktree remove --force "$W" >/dev/null 2>&1; rm -rf "$W"; '
        'git -C "$S" worktree prune\n'
        'if grep -qiE "^MEIVA_MACHINE_SERVE_GATEWAY=.?(1|true|yes|on)" "$H/.env" 2>/dev/null \\\n'
        '  && [ -d "$S/ui/web/node_modules" ] && command -v pnpm >/dev/null 2>&1 \\\n'
        f'  && ! git -C "$S" diff --quiet HEAD {quoted_new} -- ui/web \\\n'
        f'  && git -C "$S" diff --quiet HEAD {quoted_new} -- {_PREBUILD_FIXED_PATHS} \\\n'
        f'  && git -C "$S" worktree add -q --detach "$W" {quoted_new}; then\n'
        '  (cd "$W" && MEIVA_HOME="$H" MEIVA_CONFIG_FETCH=skip "$S/.venv/bin/python" '
        '-m services.supervision.roster.frontend_prebuild --stage "$W" --serving "$S") '
        '|| echo "frontend prebuild failed: meiva start builds the frontend instead"\n'
        '  if [ ! -f "$W/ui/web/.next/meiva-build-key" ]; then\n'
        '    git -C "$S" worktree remove --force "$W" >/dev/null 2>&1; rm -rf "$W"; '
        'git -C "$S" worktree prune\n'
        "  fi\n"
        "fi\n"
        "true"
    )


def prestage_command(new: str) -> str:
    quoted = shlex.quote(new)
    return (
        f"{HOME}\n"
        'tmp=$(mktemp -d "${TMPDIR:-/tmp}/meiva-prestage.XXXXXX")\n'
        "trap 'rm -rf \"$tmp\"' EXIT\n"
        f"set -- {_PRESTAGE_PATHS}\n"
        f"for opt_path in {_PRESTAGE_OPTIONAL_PATHS}; do\n"
        f'  if git -C "$S" cat-file -e {quoted}:"$opt_path" 2>/dev/null; then set -- "$@" "$opt_path"; fi\n'
        "done\n"
        f'git -C "$S" archive -o "$tmp/target.tar" {quoted} -- "$@" || exit 1\n'
        'tar -xf "$tmp/target.tar" -C "$tmp" || exit 1\n'
        'py="$S/.venv/bin/python"\n'
        f'if ! git -C "$S" diff --quiet HEAD {quoted} -- uv.lock .python-version; then\n'
        '  if [ "$(uname -s)" = Darwin ] && [ -d "$S/.venv" ]; then '
        'cp -Rc "$S/.venv" "$tmp/.venv" 2>/dev/null || rm -rf "$tmp/.venv"; fi\n'
        '  (cd "$tmp" && UV_PROJECT_ENVIRONMENT="$tmp/.venv" '
        'UV_HTTP_TIMEOUT="${UV_HTTP_TIMEOUT:-120}" env -u VIRTUAL_ENV '
        "uv sync -q --frozen --no-install-project --no-build-package meiva) || exit 1\n"
        '  py="$tmp/.venv/bin/python"\n'
        "fi\n"
        'if [ -d "$S/ui/web/node_modules" ] && [ -f "$tmp/ui/web/pnpm-lock.yaml" ] '
        f'&& ! git -C "$S" diff --quiet HEAD {quoted} -- ui/web/pnpm-lock.yaml {_PRESTAGE_OPTIONAL_PATHS} '
        "&& command -v pnpm >/dev/null 2>&1; then\n"
        '  if ! (cd "$tmp/ui/web" && CI=true pnpm fetch --frozen-lockfile --config.node-linker=isolated) >"$tmp/pnpm-fetch.log" 2>&1; then\n'
        '    cat "$tmp/pnpm-fetch.log" >&2; exit 1\n'
        "  fi\n"
        "fi\n"
        'test -f "$tmp/base/host/env/harness/convergence.py" || '
        '{ echo "target does not support external harness prestage"; exit 2; }\n'
        '(cd "$tmp" && MEIVA_HOME="$H" MEIVA_CONFIG_FETCH=skip '
        f"{target_python('$tmp', _PRESTAGE_HARNESS_SCRIPT)}) || exit 1\n"
        f"{_frontend_prebuild(quoted)}"
    )
