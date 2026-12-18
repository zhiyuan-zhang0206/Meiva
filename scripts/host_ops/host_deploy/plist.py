"""LaunchAgent plists as the deploy scripts read and plan them on a target host.

It also holds prepare's host preflight. `python -m scripts.host_ops.host_deploy host preflight
--home <H> --out <plist>` runs with the staged release's own venv and source, so the host command
line and the Claude environment it checks are the target release's, not the serving one's:

1. The installed host plist is derived again by this release (`plan_host`): its config path,
   environment, interpreter, `PATH` and every flag the release's host parser accepts carry over;
   flags it no longer knows are dropped and reported; `STRIPPED_ENV` never carries over. The
   derived plist is written to `--out`; activation installs it and reloads the host job.
2. On a host with an active Claude Code agent, `claude auth status` runs with the environment
   that derived plist gives the host. Without a login the preflight fails, so prepare fails and
   nothing switches.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import pwd
import shlex
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from base.agents.birth.harness_cli_login import CliRunner, cli_environment, cli_login
from base.api_contracts.agent_contract import Harness
from services.agent_runner.agent_host.invocation.host_runtime.__main__ import build_arg_parser
from services.agent_runner.agent_host.invocation.host_runtime.config import AgentConfig, read_config
from services.agent_runner.host_deploy import (
    LEGACY_STAGING_MARKERS as LEGACY_STAGING_MARKERS,
)
from services.agent_runner.host_deploy import LocalDeployConfig, parse_launchctl_arguments
from services.agent_runner.host_deploy import (
    find_legacy_staging_paths as find_legacy_staging_paths,
)
from services.agent_runner.host_deploy import (
    host_plist_label as host_plist_label,
)
from services.agent_runner.host_deploy import (
    render_host_plist as render_host_plist,
)
from services.agent_runner.host_deploy import (
    render_web_plist as render_web_plist,
)
from services.agent_runner.host_deploy import (
    validate_clean_plist as validate_clean_plist,
)
from services.agent_runner.host_deploy import (
    web_plist_label as web_plist_label,
)
from services.agent_runner.host_deploy.contracts import resolve_host_config_path
from services.agent_runner.host_deploy.fs_ops import write_bytes_atomic
from services.agent_runner.host_deploy.plist import derive_host_plist

from .fleet_config import FleetHostTarget

__all__ = [
    "LEGACY_STAGING_MARKERS",
    "STRIPPED_ENV",
    "HostPlan",
    "claude_login_refusal",
    "find_legacy_staging_paths",
    "has_active_claude_agent",
    "host_plist_label",
    "load_plist",
    "loaded_differs",
    "plan_host",
    "plan_installed_host",
    "plan_web",
    "plist_environment",
    "render_host_plist",
    "render_web_plist",
    "run_host_preflight",
    "string_list",
    "validate_clean_plist",
    "web_plist_label",
]

# `MEIVA_CONFIG_FETCH` is the retired fetch opt-out that units rendered before its removal still
# carry; it is stripped so a re-rendered unit does not inherit it. The host's Claude Code uses the
# user's default login, so an installed `CLAUDE_CODE_OAUTH_TOKEN` is never carried forward either.
STRIPPED_ENV: Final[frozenset[str]] = frozenset(
    {"HOME", "PATH", "MEIVA_CONFIG_FETCH", "CLAUDE_CODE_OAUTH_TOKEN"}
)

ShellRun = Callable[[str], tuple[int, bytes]]


def load_plist(raw: bytes) -> dict[str, object]:
    loaded: object = plistlib.loads(raw)  # pyright: ignore[reportAny]
    if not isinstance(loaded, dict):
        raise TypeError("plist root is not a dict")
    return {str(k): v for k, v in loaded.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def string_list(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def plist_environment(plist: Mapping[str, object]) -> dict[str, str]:
    env = plist.get("EnvironmentVariables")
    return {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def loaded_differs(run: ShellRun, label: str, plist: Mapping[str, object]) -> bool | None:
    """Whether launchd runs `label` with other arguments than `plist`; None when it is not loaded.

    launchd keeps a job's arguments from load time: a plist file changed without a `bootout` and
    `bootstrap` restarts with the old ones.
    """
    rc, out = run('launchctl print "gui/$(id -u)/"' + shlex.quote(label))
    loaded = parse_launchctl_arguments(out.decode(errors="replace")) if rc == 0 else None
    return None if loaded is None else list(loaded) != string_list(plist.get("ProgramArguments"))


@dataclass(frozen=True, slots=True)
class HostPlan:
    """The host plist a cutover installs, derived by the target release, or why there is none."""

    label: str
    rendered: bytes | None = field(default=None, repr=False)
    dropped: tuple[str, ...] = ()
    changed: bool = False
    loaded_differs: bool | None = None
    error: str | None = None

    def report(self) -> dict[str, object]:
        return {
            "label": self.label,
            "changed": self.changed,
            "dropped_args": list(self.dropped),
            "loaded_differs_from_disk": self.loaded_differs,
            "error": self.error,
        }


def plan_host(
    read: Callable[[str], bytes | None],
    run: ShellRun,
    target: FleetHostTarget,
    user_home: Path,
    parser: argparse.ArgumentParser,
) -> HostPlan:
    """The installed host plist rendered by the release whose host command line is `parser`.

    Its per-host flags, config path and environment carry over; the flags `parser` does not accept
    are dropped and reported. The rendered arguments are parsed once more, parse only, so a plist
    the target host would refuse fails the plan instead of the canary.
    """
    label, home = target.host_label, Path(target.host_home)
    path = f"{user_home}/Library/LaunchAgents/{label}.plist"
    raw = read(path)
    if raw is None:
        return HostPlan(label, error=f"no host plist at {path}")
    installed = load_plist(raw)
    stale = loaded_differs(run, label, installed)
    environment = {k: v for k, v in plist_environment(installed).items() if k not in STRIPPED_ENV}
    try:
        derived = derive_host_plist(
            string_list(installed.get("ProgramArguments")),
            parser=parser,
            environment=environment,
            host_home=home,
            user_home=user_home,
            python_bin=Path(target.python_bin),
            label=label,
            extra_path=target.extra_path,
        )
        args = string_list(load_plist(derived.rendered).get("ProgramArguments"))
        _namespace, rejected = parser.parse_known_args(args[2:])
    except (ValueError, argparse.ArgumentError) as error:
        return HostPlan(label, loaded_differs=stale, error=str(error))
    if rejected:
        return HostPlan(label, loaded_differs=stale, error=f"rejected: {rejected}")
    changed = load_plist(derived.rendered) != installed
    return HostPlan(label, derived.rendered, derived.dropped, changed, stale)


def plan_web(
    read: Callable[[str], bytes | None], run: ShellRun, target: FleetHostTarget, agents: str
) -> tuple[bytes | None, bool | None]:
    """The web plist to install, if any, and whether launchd's loaded arguments differ from it.

    It is installed (and so reloaded) when its working directory is not the host home or when
    launchd runs it with other arguments than its file holds.
    """
    raw = read(f"{agents}/{target.web_label}.plist") if target.web_label else None
    if raw is None or target.web_label is None:
        return None, None
    web = load_plist(raw)
    stale = loaded_differs(run, target.web_label, web)
    if web.get("WorkingDirectory") == target.host_home and stale is not True:
        return None, stale
    web["WorkingDirectory"] = target.host_home
    return plistlib.dumps(web, fmt=plistlib.FMT_XML, sort_keys=False), stale


def _shell(script: str) -> tuple[int, bytes]:
    done = subprocess.run(["sh", "-c", script], capture_output=True, check=False)  # noqa: S603
    return done.returncode, done.stdout


def _read(path: str) -> bytes | None:
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def plan_installed_host(
    home: Path,
    user_home: Path,
    deploy: LocalDeployConfig,
    *,
    read: Callable[[str], bytes | None] = _read,
    run: ShellRun = _shell,
) -> HostPlan:
    """The installed host plist rendered by this release, keeping its interpreter and `PATH`."""
    plist_path = f"{user_home}/Library/LaunchAgents/{deploy.host_label}.plist"
    raw = read(plist_path)
    if raw is None:
        return HostPlan(deploy.host_label, error=f"no host plist at {plist_path}")
    installed = load_plist(raw)
    args = string_list(installed.get("ProgramArguments"))
    target = FleetHostTarget(
        name=deploy.host_label,
        ssh_target=None,
        host_home=str(home),
        python_bin=args[0] if args else str(deploy.python_bin),
        uv_bin=str(deploy.uv_bin),
        node_bin=str(deploy.node_bin or ""),
        pnpm_bin=str(deploy.pnpm_bin or ""),
        host_label=deploy.host_label,
        web_label=deploy.web_label,
        extra_path=plist_environment(installed).get("PATH") or deploy.extra_path,
    )
    return plan_host(read, run, target, user_home, build_arg_parser(exit_on_error=False))


def has_active_claude_agent(agents: list[AgentConfig]) -> bool:
    return any(a.activate and a.harness is Harness.CLAUDE_CODE for a in agents)


def claude_login_refusal(
    node: str,
    claude_bin: Path | None,
    environment: dict[str, str],
    *,
    now: datetime,
    runner: CliRunner = subprocess.run,
) -> str | None:
    """Why the host unit's Claude Code would have no login, or None when it has one."""
    if claude_bin is None:
        return f"{node} has an active Claude Code agent but host.json names no claude executable"
    home = Path(environment["HOME"])
    env = cli_environment(
        Harness.CLAUDE_CODE, environment, home=home, path_env=environment.get("PATH")
    )
    evidence = cli_login(
        Harness.CLAUDE_CODE, str(claude_bin), environment=env, now=now, runner=runner
    )
    if evidence.signed_in is True:
        return None
    return f"the user must run `claude` once in {node}'s GUI Terminal ({evidence.detail})"


def run_host_preflight(
    home: Path,
    out: Path,
    *,
    user_home: Path,
    read: Callable[[str], bytes | None] = _read,
    run: ShellRun = _shell,
    cli_runner: CliRunner = subprocess.run,
    now: datetime | None = None,
) -> dict[str, object]:
    """Derive the host plist into `out` and check the Claude login; raises with the refusal."""
    resolved = home.resolve()
    config = read_config(resolve_host_config_path(resolved), home=resolved)
    if config.deploy is None:
        raise ValueError(f"{resolved} host.json has no deploy section")
    plan = plan_installed_host(resolved, user_home, config.deploy, read=read, run=run)
    if plan.error is not None or plan.rendered is None:
        raise ValueError(f"host plist refused: {plan.error}")
    if has_active_claude_agent(config.agents):
        # launchd gives a gui agent its account name; the macOS Claude Code CLI finds its Keychain
        # login by it, so the check runs with it too.
        account = pwd.getpwuid(os.getuid()).pw_name
        environment = {
            "USER": account,
            "LOGNAME": account,
            **plist_environment(load_plist(plan.rendered)),
        }
        refusal = claude_login_refusal(
            config.node,
            config.claude,
            environment,
            now=datetime.now(UTC) if now is None else now,
            runner=cli_runner,
        )
        if refusal is not None:
            raise RuntimeError(refusal)
    write_bytes_atomic(out, plan.rendered, mode=0o600)
    return {"host_plist": plan.report(), "out": str(out)}
