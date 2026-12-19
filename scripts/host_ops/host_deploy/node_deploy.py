from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from base.native_process.loaded_commit import read_release_record
from base.native_process.os_platform import Platform
from base.paths.home import user_home as resolve_user_home
from services.agent_runner.agent_host.invocation.host_runtime.config import read_bootstrap_config
from services.agent_runner.host_deploy import (
    DEFAULT_HOST_LABEL,
    Clock,
    CoreHostDeployer,
    DetachedSpawner,
    HealthProbe,
    Monotonic,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    default_probe_url,
    default_run_subprocess,
    default_spawn_detached,
    deploy_plist_label,
    host_plist_label,
    read_symlink_target,
    run_transient_update,
    select_deployment,
)
from services.agent_runner.host_deploy.contracts import (
    ActivateSpec,
    DeployResult,
    resolve_host_config_path,
    validate_release_id,
)


@dataclass(slots=True)
class NodeDeployer(CoreHostDeployer):
    uid: int = os.geteuid()  # type: ignore[assignment]
    clock: Clock = lambda: datetime.now(UTC)
    monotonic: Monotonic = time.monotonic
    sleep: Sleep = time.sleep
    run_subprocess: SubprocessRunner = default_run_subprocess
    probe_url: UrlProbe = default_probe_url
    probe_health: HealthProbe | None = None
    spawn_detached: DetachedSpawner = default_spawn_detached
    graceful_timeout_s: float = 30.0
    path_env: str = os.environ.get("PATH", "/usr/bin:/bin")  # type: ignore[assignment]
    python_executable: Path | None = Path(sys.executable)


def build_default_deployer(
    *,
    home: Path,
    config: Path | None = None,
    user_home: Path | None = None,
    port: int = 18281,
    browser_port: int | None = None,
    label: str | None = None,
    node_name: str | None = None,
) -> NodeDeployer:
    resolved_home = home.resolve()
    resolved_label = (
        label
        if label is not None
        else (host_plist_label(node_name) if node_name is not None else DEFAULT_HOST_LABEL)
    )
    return NodeDeployer(
        home=resolved_home,
        config_path=(
            resolve_host_config_path(resolved_home) if config is None else config.resolve()
        ),
        user_home=(resolve_user_home() if user_home is None else user_home).resolve(),
        port=port,
        browser_port=browser_port,
        label=resolved_label,
        uid=os.geteuid(),
        supervisor=select_deployment(
            platform=Platform.current().system,
            run_subprocess=default_run_subprocess,
            sleep=time.sleep,
            monotonic=time.monotonic,
        ),
    )


def activate_prepared_release(
    deployer: NodeDeployer,
    release_id: str,
    *,
    drain_timeout_s: float,
    health_timeout_s: float,
    force: bool,
    detached_command: Sequence[str] | None,
    port: int | None = None,
    update: Callable[[ActivateSpec], DeployResult] | None = None,
) -> DeployResult | None:
    """Use the fleet cutover for a prepared release."""
    record = read_release_record(deployer.releases_dir / validate_release_id(release_id))
    if record is None:
        return None
    host = read_bootstrap_config(deployer.config_path, home=deployer.home)
    cfg = host.deploy
    if cfg is None:
        raise ValueError("a prepared fleet release requires a host deploy configuration")
    if detached_command is not None:
        pid = deployer.spawn_detached(
            detached_command,
            deployer.home / "logs" / f"deploy-{release_id}.log",
        )
        current, previous = map(
            read_symlink_target, (deployer.current_link, deployer.previous_link)
        )
        return DeployResult(
            release_id,
            "scheduled_detached",
            str(current) if current else None,
            str(previous) if previous else None,
            f"Spawned detached activation process pid={pid}",
        )
    spec = ActivateSpec(
        release_id=release_id,
        commit_sha=record.commit,
        host_home=str(deployer.home),
        config_path=str(deployer.config_path),
        user_home=str(deployer.user_home),
        node_name=host.node,
        local_token_file=str(host.local_token_file),
        uid=deployer.uid,
        port=host.port if port is None else port,
        browser_port=cfg.browser_port,
        web_port=cfg.web_port,
        host_label=cfg.host_label,
        web_label=cfg.web_label,
        deploy_label=deploy_plist_label(host.node, release_id),
        plist_path=None,
        drain_timeout_s=drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=cfg.web_health_timeout_s,
        keep_releases=cfg.keep_releases,
        force=force,
        python_bin=str(cfg.python_bin),
        extra_path=cfg.extra_path,
        node_bin=None if cfg.node_bin is None else str(cfg.node_bin),
        credentials_file=(
            None
            if host.credentials_file is None
            else str((deployer.home / host.credentials_file).resolve())
        ),
        deploy=cfg,
        memory_search_uri=host.memory_search_uri,
    )
    if update is not None:
        return update(spec)
    return run_transient_update(
        spec,
        clock=deployer.clock,
        monotonic=deployer.monotonic,
        sleep=deployer.sleep,
        supervisor=deployer.supervisor,
        run_subprocess=deployer.run_subprocess,
        probe_url=deployer.probe_url,
    )
