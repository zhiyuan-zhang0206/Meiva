"""LaunchAgent plists as the deploy scripts read and plan them on a target host.

It also holds prepare's host preflight. `python -m scripts.host_ops.host_deploy host preflight
--home <H> --out <plist>` runs with the staged release's own venv and source, so the host command
line is validated by the target release's parser. The installed config path, interpreter, `PATH`,
allowed environment variables and accepted flags carry over. The plan reports dropped flags and
writes the derived plist to `--out` for activation to install.
"""

from __future__ import annotations

import argparse
import plistlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from services.agent_runner.agent_host.invocation.host_runtime.__main__ import build_arg_parser
from services.agent_runner.agent_host.invocation.host_runtime.config import read_deploy_config
from services.agent_runner.host_deploy import (
    LEGACY_STAGING_MARKERS as LEGACY_STAGING_MARKERS,
)
from services.agent_runner.host_deploy import LocalDeployConfig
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
from services.agent_runner.host_deploy.plist import (
    derive_host_plist,
    sidecar_plist_label,
    validate_browser_sidecar_plist,
)

__all__ = [
    "LEGACY_STAGING_MARKERS",
    "STRIPPED_ENV",
    "HostPlan",
    "find_legacy_staging_paths",
    "host_plist_label",
    "load_plist",
    "plan_installed_host",
    "plist_environment",
    "render_host_plist",
    "render_web_plist",
    "run_host_preflight",
    "string_list",
    "validate_clean_plist",
    "web_plist_label",
]

# `MEIVA_CONFIG_FETCH` is the retired fetch opt-out that units rendered before its removal still
# carry; it is stripped so a re-rendered unit does not inherit it. `CLAUDE_CODE_OAUTH_TOKEN` now
# comes from the host credentials file named by host.json, so an installed plist copy is stripped
# rather than carried forward.
STRIPPED_ENV: Final[frozenset[str]] = frozenset(
    {"HOME", "PATH", "MEIVA_CONFIG_FETCH", "CLAUDE_CODE_OAUTH_TOKEN"}
)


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


@dataclass(frozen=True, slots=True)
class HostPlan:
    """The host plist activation installs, derived by the target release, or why there is none."""

    label: str
    rendered: bytes | None = field(default=None, repr=False)
    dropped: tuple[str, ...] = ()
    changed: bool = False
    error: str | None = None

    def report(self) -> dict[str, object]:
        return {
            "label": self.label,
            "changed": self.changed,
            "dropped_args": list(self.dropped),
            "error": self.error,
        }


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
) -> HostPlan:
    """The installed host plist rendered by this release, keeping its interpreter and `PATH`."""
    label = deploy.host_label
    plist_path = f"{user_home}/Library/LaunchAgents/{label}.plist"
    raw = read(plist_path)
    if raw is None:
        return HostPlan(label, error=f"no host plist at {plist_path}")
    installed = load_plist(raw)
    args = string_list(installed.get("ProgramArguments"))
    environment = plist_environment(installed)
    parser = build_arg_parser(exit_on_error=False)
    try:
        derived = derive_host_plist(
            args,
            parser=parser,
            environment={k: v for k, v in environment.items() if k not in STRIPPED_ENV},
            host_home=home,
            user_home=user_home,
            python_bin=Path(args[0]) if args else deploy.python_bin,
            label=label,
            extra_path=environment.get("PATH") or deploy.extra_path,
        )
        rendered = load_plist(derived.rendered)
        _, rejected = parser.parse_known_args(string_list(rendered.get("ProgramArguments"))[2:])
    except (ValueError, argparse.ArgumentError) as error:
        return HostPlan(label, error=str(error))
    if rejected:
        return HostPlan(label, error=f"rejected: {rejected}")
    return HostPlan(label, derived.rendered, derived.dropped, rendered != installed)


def run_host_preflight(
    home: Path,
    out: Path,
    *,
    user_home: Path,
    read: Callable[[str], bytes | None] = _read,
) -> dict[str, object]:
    """Derive and validate the host plist, then write it to `out`."""
    resolved = home.resolve()
    config = read_deploy_config(resolve_host_config_path(resolved), home=resolved)
    if config.deploy is None:
        raise ValueError(f"{resolved} host.json has no deploy section")
    browser_plist = (
        Path(user_home)
        / "Library"
        / "LaunchAgents"
        / f"{sidecar_plist_label(config.node, 'browser')}.plist"
    )
    if browser_plist.is_file():
        raw_browser = read(str(browser_plist))
        if raw_browser is None:
            raise ValueError(f"Cannot read installed browser sidecar plist {browser_plist}")
        validate_browser_sidecar_plist(browser_plist, raw_browser, host_name=config.node)
    plan = plan_installed_host(resolved, user_home, config.deploy, read=read)
    if plan.error is not None or plan.rendered is None:
        raise ValueError(f"host plist refused: {plan.error}")
    write_bytes_atomic(out, plan.rendered, mode=0o600)
    return {"host_plist": plan.report(), "out": str(out)}
