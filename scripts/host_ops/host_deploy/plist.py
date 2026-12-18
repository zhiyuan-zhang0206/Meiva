"""LaunchAgent plists as the deploy scripts read and plan them on a target host."""

from __future__ import annotations

import argparse
import plistlib
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from services.agent_runner.host_deploy import (
    LEGACY_STAGING_MARKERS as LEGACY_STAGING_MARKERS,
)
from services.agent_runner.host_deploy import (
    find_legacy_staging_paths as find_legacy_staging_paths,
)
from services.agent_runner.host_deploy import (
    host_plist_label as host_plist_label,
)
from services.agent_runner.host_deploy import parse_launchctl_arguments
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
from services.agent_runner.host_deploy.plist import derive_host_plist

from .fleet_config import FleetHostTarget

__all__ = [
    "LEGACY_STAGING_MARKERS",
    "STRIPPED_ENV",
    "HostPlan",
    "find_legacy_staging_paths",
    "host_plist_label",
    "load_plist",
    "loaded_differs",
    "plan_host",
    "plan_web",
    "plist_environment",
    "render_host_plist",
    "render_web_plist",
    "string_list",
    "validate_clean_plist",
    "web_plist_label",
]

# `MEIVA_CONFIG_FETCH` is the retired fetch opt-out that units rendered before its removal still
# carry; it is stripped so a re-rendered unit does not inherit it.
STRIPPED_ENV: Final[frozenset[str]] = frozenset({"HOME", "PATH", "MEIVA_CONFIG_FETCH"})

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
