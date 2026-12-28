"""`meiva root install|status|uninstall`: manage the resident `meiva-root` supervisor."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from subprocess import TimeoutExpired

import httpx

from base.api_contracts.host.root import ROOT_STATUS_PATH, RootStatusReply
from base.host.env.process_lifecycle import DeployOperation, deploy_timeout_s
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.host_deploy import HostLayout, SubprocessRunner, select_deployment
from meiva_meta_harness.host_root.config import load_root_config, read_bearer_token
from meiva_meta_harness.host_root.install import (
    install_root,
    root_unit_status,
    staged_rust_root_binary,
    uninstall_root,
)


def deploy_runner(runtime: CommandRuntime) -> SubprocessRunner:
    def run(
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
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

    return run


def _select_root_binary(host_home: Path, explicit: Path | None) -> Path:
    if explicit is None:
        staged = staged_rust_root_binary(host_home)
        if staged is None:
            raise ValueError("no staged meiva-host-root binary; pass --root-bin PATH")
        return staged
    if not explicit.is_absolute():
        raise ValueError("--root-bin must be an absolute path")
    if not explicit.is_file() or not os.access(explicit, os.X_OK):
        raise ValueError(f"meiva-host-root binary is missing or not executable: {explicit}")
    return explicit


def cmd_root_install(
    runtime: CommandRuntime,
    *,
    root_bin: Path | None = None,
    allow_non_aqua: bool = False,
) -> int:
    run = deploy_runner(runtime)
    try:
        config = load_root_config(runtime.host_home, user_home=runtime.session.user_home)
        supervisor = select_deployment(
            platform=runtime.host.platform.system,
            run_subprocess=run,
            sleep=runtime.timers.sleep,
            monotonic=runtime.timers.monotonic,
        )
        chosen_root = _select_root_binary(config.host_home, root_bin)
        current_python = HostLayout(config.host_home).current_link / ".venv" / "bin" / "python"
        bootstrap_python = (
            Path(runtime.host.platform.executable)
            if root_bin is not None and not current_python.is_file()
            else None
        )
        unit_path = install_root(
            config,
            platform=runtime.host.platform.system,
            environ=runtime.host.environ,
            run_subprocess=run,
            supervisor=supervisor,
            bootstrap_python=bootstrap_python,
            root_bin=chosen_root,
            uid=runtime.host.uid,
            allow_non_aqua=allow_non_aqua,
        )
    except (NotImplementedError, OSError, RuntimeError, TimeoutExpired, ValueError) as exc:
        print(f"meiva root install: {exc}", file=runtime.terminal.stderr)
        return 1
    print(
        f"installed {unit_path} (http://{config.bind_host}:{config.root_port})",
        file=runtime.terminal.stdout,
    )
    return 0


def _probe_http_status(host: str, port: int, host_home: Path) -> RootStatusReply | None:
    token = read_bearer_token(host_home)
    if token is None:
        return None
    try:
        resp = httpx.get(
            f"http://{host}:{port}{ROOT_STATUS_PATH}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
            trust_env=False,
        )
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        return RootStatusReply.model_validate_json(resp.content)
    except ValueError:
        return None


def cmd_root_status(runtime: CommandRuntime, *, as_json: bool = False) -> int:
    run = deploy_runner(runtime)
    try:
        config = load_root_config(runtime.host_home, user_home=runtime.session.user_home)
        supervisor = select_deployment(
            platform=runtime.host.platform.system,
            run_subprocess=run,
            sleep=runtime.timers.sleep,
            monotonic=runtime.timers.monotonic,
        )
        status = root_unit_status(
            config,
            platform=runtime.host.platform.system,
            supervisor=supervisor,
            uid=runtime.host.uid,
        )
    except (NotImplementedError, OSError, RuntimeError, TimeoutExpired, ValueError) as exc:
        print(f"meiva root status: {exc}", file=runtime.terminal.stderr)
        return 1
    live = _probe_http_status(config.bind_host, config.root_port, config.host_home)
    if as_json:
        payload: dict[str, object] = {
            "node": config.node,
            "endpoint": f"http://{config.bind_host}:{config.root_port}",
            "state": status.state.value,
            "pid": status.pid,
            "live": None if live is None else live.model_dump(mode="json"),
        }
        print(json.dumps(payload, indent=2), file=runtime.terminal.stdout)
        return 0
    pid_note = f" (pid={status.pid})" if status.pid is not None else ""
    print(
        f"meiva-root {config.node}: {status.state.value}{pid_note} "
        f"endpoint=http://{config.bind_host}:{config.root_port}",
        file=runtime.terminal.stdout,
    )
    if live is not None:
        print(
            f"  current={live.current_release} previous={live.previous_release} "
            f"host_healthy={live.host_healthy} web_healthy={live.web_healthy} "
            f"bridges={len(live.bridges)}",
            file=runtime.terminal.stdout,
        )
        for line in live.degraded:
            print(f"  does not work: {line}", file=runtime.terminal.stdout)
    return 0


def cmd_root_uninstall(runtime: CommandRuntime) -> int:
    run = deploy_runner(runtime)
    try:
        config = load_root_config(runtime.host_home, user_home=runtime.session.user_home)
        supervisor = select_deployment(
            platform=runtime.host.platform.system,
            run_subprocess=run,
            sleep=runtime.timers.sleep,
            monotonic=runtime.timers.monotonic,
        )
        unit_path = uninstall_root(
            config,
            platform=runtime.host.platform.system,
            supervisor=supervisor,
            uid=runtime.host.uid,
        )
    except (NotImplementedError, OSError, RuntimeError, TimeoutExpired, ValueError) as exc:
        print(f"meiva root uninstall: {exc}", file=runtime.terminal.stderr)
        return 1
    print(f"removed {unit_path}", file=runtime.terminal.stdout)
    return 0


__all__ = ["cmd_root_install", "cmd_root_status", "cmd_root_uninstall", "deploy_runner"]
