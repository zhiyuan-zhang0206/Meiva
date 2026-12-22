from __future__ import annotations

import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from base.native_process.loaded_commit import read_release_record
from base.native_process.os_platform import Platform
from base.paths.home import user_home as resolve_user_home
from meiva_meta_harness.agent_host.invocation.host_runtime.config import read_bootstrap_config
from meiva_meta_harness.host.system.process_supervisor import ServiceRef
from meiva_meta_harness.host_deploy import (
    Clock,
    CoreHostDeployer,
    DetachedSpawner,
    Monotonic,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    default_probe_url,
    default_run_subprocess,
    default_spawn_detached,
    read_symlink_target,
    run_transient_update,
    select_deployment,
)
from meiva_meta_harness.host_deploy.contracts import (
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
    spawn_detached: DetachedSpawner = default_spawn_detached
    path_env: str = os.environ.get("PATH", "/usr/bin:/bin")  # type: ignore[assignment]


def build_default_deployer(
    *,
    home: Path,
    config: Path | None = None,
    user_home: Path | None = None,
) -> NodeDeployer:
    resolved_home = home.resolve()
    return NodeDeployer(
        home=resolved_home,
        config_path=(
            resolve_host_config_path(resolved_home) if config is None else config.resolve()
        ),
        user_home=(resolve_user_home() if user_home is None else user_home).resolve(),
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
) -> DeployResult:
    """Use the fleet activation for a staged release."""
    release_dir = deployer.releases_dir / validate_release_id(release_id)
    record = read_release_record(release_dir)
    if record is None:
        raise FileNotFoundError(f"Staged release not found: {release_dir}")
    host = read_bootstrap_config(deployer.config_path, home=deployer.home)
    cfg = host.deploy
    if cfg is None:
        raise ValueError("a prepared fleet release requires a host deploy configuration")
    # A platform whose supervisor is not implemented refuses here, before anything changes.
    _ = deployer.supervisor.status(ServiceRef(cfg.host_label, deployer.uid))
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
        uid=deployer.uid,
        port=host.port if port is None else port,
        browser_port=cfg.browser_port,
        web_port=cfg.web_port,
        host_label=cfg.host_label,
        web_label=cfg.web_label,
        drain_timeout_s=drain_timeout_s,
        health_timeout_s=health_timeout_s,
        web_health_timeout_s=cfg.web_health_timeout_s,
        keep_releases=cfg.keep_releases,
        force=force,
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
