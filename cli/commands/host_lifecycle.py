"""Start or stop the local Agent Host without switching releases."""

from __future__ import annotations

import argparse
import plistlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from subprocess import TimeoutExpired

from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.options import options
from base.host.boundary.untyped import object_of
from base.host.host_bootstrap import DEFAULT_HOST_PORT
from cli.database.runtime import CommandRuntime
from services.agent_runner.host_deploy import (
    DEFAULT_BROWSER_PORT,
    CoreHostDeployer,
    host_plist_label,
    resolve_host_config_path,
    running_host_local_endpoint,
    select_deployment,
)

_ARGS = TypeAdapter(list[str])


@dataclass(frozen=True)
class _BrowserOptions:
    browser_port: int


def _browser_port(plist: Path) -> int:
    doc = object_of(plistlib.loads, plist.read_bytes())
    if not is_object_dict(doc):
        raise ValueError(f"{plist} is not a LaunchAgent plist")
    args = _ARGS.validate_python(doc.get("ProgramArguments"), strict=True)
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    _ = parser.add_argument("--browser-port", type=int, default=DEFAULT_BROWSER_PORT)
    parsed, _ = parser.parse_known_args(args)
    return options(parsed, _BrowserOptions).browser_port


def cmd_host_lifecycle(runtime: CommandRuntime, *, start: bool) -> int:
    action = "start" if start else "stop"
    if runtime.host.platform.system != "darwin":
        print(
            f"meiva {action}: the local Agent Host needs macOS launchd",
            file=runtime.terminal.stderr,
        )
        return 1

    def run(
        args: Sequence[str], env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        result = runtime.host.run(
            args, timeout=60.0, capture_output=True, text=True, env=env, cwd=cwd
        )
        return result.returncode, result.stdout + result.stderr

    try:
        user_home = runtime.session.user_home
        home = runtime.host_home
        config_path = resolve_host_config_path(home)
        label = host_plist_label(runtime.machine.name())
        plist = user_home / "Library" / "LaunchAgents" / f"{label}.plist"
        deployer = CoreHostDeployer(
            home=home,
            config_path=config_path,
            user_home=user_home,
            port=running_host_local_endpoint(config_path)[0] if start else DEFAULT_HOST_PORT,
            browser_port=_browser_port(plist) if start else None,
            clock=runtime.clock.now,
            monotonic=runtime.timers.monotonic,
            sleep=runtime.timers.sleep,
            uid=runtime.host.uid,
            supervisor=select_deployment(
                platform=runtime.host.platform.system,
                run_subprocess=run,
                sleep=runtime.timers.sleep,
                monotonic=runtime.timers.monotonic,
            ),
            label=label,
            run_subprocess=run,
        )
        if start:
            deployer.start()
        else:
            deployer.stop()
    except (RuntimeError, ValueError, OSError, TimeoutExpired, argparse.ArgumentError) as exc:
        print(f"meiva {action}: {exc}", file=runtime.terminal.stderr)
        return 1
    print(f"{label} is {'healthy' if start else 'stopped'}", file=runtime.terminal.stdout)
    return 0
