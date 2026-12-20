"""Start or stop the local Agent Host without switching releases."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path
from subprocess import TimeoutExpired

from base.host.env.process_lifecycle import DeployOperation, deploy_timeout_s
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.host.host_bootstrap import DEFAULT_HOST_PORT
from meiva_meta_harness.host_deploy import (
    DEFAULT_BROWSER_PORT,
    CoreHostDeployer,
    host_plist_label,
    resolve_host_config_path,
    running_host_local_endpoint,
    select_deployment,
)
from meiva_meta_harness.host_deploy.node_deploy import read_configured_deploy


def cmd_host_lifecycle(runtime: CommandRuntime, *, start: bool) -> int:
    action = "start" if start else "stop"
    if runtime.host.platform.system != "darwin":
        print(
            f"meiva {action}: the local Agent Host needs macOS launchd",
            file=runtime.terminal.stderr,
        )
        return 1

    def run(
        args: Sequence[str],
        env: dict[str, str] | None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        result = runtime.host.run(
            args,
            timeout=deploy_timeout_s(operation),
            capture_output=True,
            text=True,
            env=env,
            cwd=cwd,
        )
        return result.returncode, result.stdout + result.stderr

    try:
        user_home = runtime.session.user_home
        home = runtime.host_home
        config_path = resolve_host_config_path(home)
        label = host_plist_label(runtime.machine.name())
        deploy = read_configured_deploy(config_path)
        browser_port = (
            (deploy.browser_port if deploy is not None else DEFAULT_BROWSER_PORT) if start else None
        )
        deployer = CoreHostDeployer(
            home=home,
            config_path=config_path,
            user_home=user_home,
            port=running_host_local_endpoint(config_path)[0] if start else DEFAULT_HOST_PORT,
            browser_port=browser_port,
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
