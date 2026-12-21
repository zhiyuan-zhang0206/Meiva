"""Lifecycle operations executed by `meiva-root` via injected effects."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from base.api_contracts.host.root import (
    RootActivateReply,
    RootActivateRequest,
    RootLifecycleReply,
    RootLifecycleRequest,
    RootServiceState,
    RootStatusReply,
)
from base.host.boundary.json_values import is_object_list
from base.native_process.loaded_commit import read_release_record
from base.paths import harness_root
from meiva_meta_harness.host.net.peer_exchange import (
    HOST_QUIESCE_PATH,
    HostQuiesceReply,
    HostQuiesceRequest,
)
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessSupervisor,
    ServiceRef,
    ServiceState,
    UnitSpec,
)
from meiva_meta_harness.host_deploy import (
    ActivateSpec,
    Clock,
    DeployResult,
    HealthProbe,
    HostLayout,
    HttpPost,
    Monotonic,
    PruneFn,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    atomic_symlink,
    discover_installed_services,
    prune_superseded,
    read_deploy_status,
    read_symlink_target,
    run_transient_update,
    validate_release_id,
)

from .bridges import (
    BridgeUnit,
    bridge_release_python,
    discover_bridges,
    prune_bridge_releases,
    retarget_bridge_plist,
)
from .config import RootConfig, read_bearer_token
from .staging import StageOutcome, StageSteps, stage_release

_log = logging.getLogger(__name__)
_POLL_INTERVAL_S = 0.25
_BRIDGE_RELOAD_TIMEOUT_S = 60.0

StageFn = Callable[..., StageOutcome]


def _default_activate_host(
    spec: ActivateSpec,
    effects: RootEffects,
) -> tuple[DeployResult, tuple[str, ...]]:
    result = run_transient_update(
        spec,
        clock=effects.clock,
        monotonic=effects.monotonic,
        sleep=effects.sleep,
        supervisor=effects.supervisor,
        run_subprocess=effects.run_subprocess,
        probe_health=effects.probe_health,
        probe_url=effects.probe_url,
        http_post=effects.http_post,
        prune=effects.prune,
    )
    status_path = (
        HostLayout(Path(spec.host_home).resolve()).deploy_runs_dir / f"{spec.release_id}.json"
    )
    doc = read_deploy_status(status_path)
    raw = doc.get("restarted_services") if doc is not None else None
    restarted = tuple(item for item in raw if isinstance(item, str)) if is_object_list(raw) else ()
    return result, restarted


type ActivateHostFn = Callable[[ActivateSpec, RootEffects], tuple[DeployResult, tuple[str, ...]]]


@dataclass(frozen=True, slots=True)
class RootEffects:
    """Injected OS, network, timing, and staging collaborators for `meiva-root`."""

    supervisor: ProcessSupervisor
    uid: int
    run_subprocess: SubprocessRunner
    probe_health: HealthProbe
    probe_url: UrlProbe
    http_post: HttpPost
    clock: Clock
    monotonic: Monotonic
    sleep: Sleep
    prune: PruneFn = prune_superseded
    activate_host: ActivateHostFn = _default_activate_host
    stage_steps: StageSteps | None = None
    stage_fn: StageFn = stage_release


def _service_state(name: str, label: str, *, effects: RootEffects) -> RootServiceState:
    st = effects.supervisor.status(ServiceRef(label, effects.uid))
    return RootServiceState(
        name=name,
        label=label,
        running=st.state is ServiceState.RUNNING,
        pid=st.pid,
    )


def _link_name(link: Path) -> str | None:
    target = read_symlink_target(link)
    return None if target is None else target.name


def _host_health(config: RootConfig, effects: RootEffects) -> bool:
    urls = [f"http://127.0.0.1:{config.local_port}/healthz"]
    if config.deploy.browser_port != config.local_port:
        urls.append(f"http://127.0.0.1:{config.deploy.browser_port}/healthz")
    return all(effects.probe_health(url, 2.0)[0] for url in urls)


def _web_health(config: RootConfig, effects: RootEffects) -> bool:
    return effects.probe_url(f"http://127.0.0.1:{config.deploy.web_port}/login", 2.0)


def _wait_until(predicate: Callable[[], bool], *, timeout_s: float, effects: RootEffects) -> bool:
    deadline = effects.monotonic() + max(0.0, timeout_s)
    while not predicate():
        if effects.monotonic() >= deadline:
            return False
        effects.sleep(_POLL_INTERVAL_S)
    return True


def _discover_services(config: RootConfig) -> dict[str, str]:
    return discover_installed_services(
        config.agents_dir,
        config.node,
        host_label=config.deploy.host_label,
        web_label=config.deploy.web_label,
    )


def get_root_status(
    config: RootConfig,
    *,
    effects: RootEffects,
    root_pid: int,
    root_sha: str | None,
) -> RootStatusReply:
    """Inspect release links, supervised services, bridges, and local health endpoints."""
    layout = HostLayout(config.host_home)
    services_map = _discover_services(config)
    services = tuple(
        _service_state(kind, label, effects=effects) for kind, label in services_map.items()
    )
    bridges = tuple(
        _service_state(unit.label, unit.label, effects=effects)
        for unit in discover_bridges(config.agents_dir)
    )
    return RootStatusReply(
        node=config.node,
        root_pid=root_pid,
        root_sha=root_sha,
        current_release=_link_name(layout.current_link),
        previous_release=_link_name(layout.previous_link),
        host_healthy=_host_health(config, effects),
        web_healthy="web" in services_map and _web_health(config, effects),
        services=services,
        bridges=bridges,
    )


def _drain_host_if_running(
    config: RootConfig,
    host_label: str,
    *,
    timeout_s: float,
    effects: RootEffects,
) -> None:
    if timeout_s <= 0:
        return
    if (
        effects.supervisor.status(ServiceRef(host_label, effects.uid)).state
        is not ServiceState.RUNNING
    ):
        return
    token = read_bearer_token(config.host_home)
    if token is None:
        raise RuntimeError("meiva.token unavailable for host quiesce")
    url = f"http://127.0.0.1:{config.local_port}{HOST_QUIESCE_PATH}"
    body = HostQuiesceRequest(timeout_s=timeout_s).model_dump(mode="json", exclude_defaults=True)
    try:
        status, reply_raw = effects.http_post(url, body, token, timeout_s + 5.0)
    except OSError as exc:
        _log.warning("Host quiesce connection failed before stop; proceeding to stop: %s", exc)
        return
    if status != 200:
        raise RuntimeError(f"host quiesce rejected (HTTP {status})")
    reply = HostQuiesceReply.model_validate(reply_raw)
    if not reply.ok or not reply.quiescing:
        raise RuntimeError("host did not enter quiesce")


def _stop_order(services: dict[str, str], bridges: tuple[BridgeUnit, ...]) -> list[str]:
    labels = [unit.label for unit in bridges]
    if "web" in services:
        labels.append(services["web"])
    for kind, label in services.items():
        if kind not in {"host", "web"}:
            labels.append(label)
    if "host" in services:
        labels.append(services["host"])
    return labels


def _stop_single_unit(
    label: str,
    *,
    timeout_s: float,
    effects: RootEffects,
) -> None:
    ref = ServiceRef(label, effects.uid)
    effects.supervisor.stop(ref, timeout_s=timeout_s)
    if not _wait_until(
        lambda: effects.supervisor.status(ref).state is not ServiceState.RUNNING,
        timeout_s=timeout_s,
        effects=effects,
    ):
        raise TimeoutError(f"Service {label} did not exit after stop")


def stop_services(
    config: RootConfig,
    req: RootLifecycleRequest,
    *,
    effects: RootEffects,
) -> RootLifecycleReply:
    """Drain host if running, then stop bridges, web, sidecars, and host; root stays up."""
    stopped: list[str] = []
    try:
        services = _discover_services(config)
        bridges = discover_bridges(config.agents_dir) if req.include_bridges else ()
        if "host" in services:
            _drain_host_if_running(
                config, services["host"], timeout_s=req.drain_timeout_s, effects=effects
            )
        stop_timeout_s = max(1.0, req.drain_timeout_s)
        for label in _stop_order(services, bridges):
            _stop_single_unit(label, timeout_s=stop_timeout_s, effects=effects)
            stopped.append(label)
    except Exception as exc:
        return RootLifecycleReply(
            node=config.node,
            ok=False,
            action="stop",
            stopped_or_started=tuple(stopped),
            error=str(exc),
        )
    return RootLifecycleReply(
        node=config.node,
        ok=True,
        action="stop",
        stopped_or_started=tuple(stopped),
    )


def _start_single_unit(
    kind: str,
    label: str,
    config: RootConfig,
    req: RootLifecycleRequest,
    *,
    effects: RootEffects,
) -> None:
    ref = ServiceRef(label, effects.uid)
    unit_path = config.agents_dir / f"{label}.plist"
    effects.supervisor.start(ref, unit_path=unit_path)
    if kind == "host":
        if not _wait_until(
            lambda: _host_health(config, effects), timeout_s=req.health_timeout_s, effects=effects
        ):
            raise RuntimeError("host health probe failed after start")
    elif kind == "web":
        if not _wait_until(
            lambda: _web_health(config, effects),
            timeout_s=req.web_health_timeout_s,
            effects=effects,
        ):
            raise RuntimeError(f"web did not serve /login on port {config.deploy.web_port}")
    elif not _wait_until(
        lambda r=ref: effects.supervisor.status(r).state is ServiceState.RUNNING,
        timeout_s=req.health_timeout_s,
        effects=effects,
    ):
        raise RuntimeError(f"{kind} ({label}) is not running after start")


def _start_order(
    services: dict[str, str], bridges: tuple[BridgeUnit, ...]
) -> list[tuple[str, str]]:
    ordered: list[tuple[str, str]] = []
    if "host" in services:
        ordered.append(("host", services["host"]))
    for kind, label in services.items():
        if kind not in {"host", "web"}:
            ordered.append((kind, label))
    if "web" in services:
        ordered.append(("web", services["web"]))
    for unit in bridges:
        ordered.append(("bridge", unit.label))
    return ordered


def start_services(
    config: RootConfig,
    req: RootLifecycleRequest,
    *,
    effects: RootEffects,
) -> RootLifecycleReply:
    """Start host, sidecars, web, and optional bridges, verifying health probes."""
    started: list[str] = []
    try:
        services = _discover_services(config)
        bridges = discover_bridges(config.agents_dir) if req.include_bridges else ()
        for kind, label in _start_order(services, bridges):
            _start_single_unit(kind, label, config, req, effects=effects)
            started.append(label)
    except Exception as exc:
        return RootLifecycleReply(
            node=config.node,
            ok=False,
            action="start",
            stopped_or_started=tuple(started),
            error=str(exc),
        )
    return RootLifecycleReply(
        node=config.node,
        ok=True,
        action="start",
        stopped_or_started=tuple(started),
    )


def _switch_harness_current(config: RootConfig, commit_sha: str) -> None:
    if config.meiva_harness_executable is None:
        return
    root = harness_root(config.meiva_home)
    candidate = root / "releases" / commit_sha
    if candidate.is_dir():
        atomic_symlink(root / "current", candidate)


def _activate_bridges(
    bridges: tuple[BridgeUnit, ...],
    *,
    python_bin: Path,
    timeout_s: float,
    effects: RootEffects,
) -> tuple[str, ...]:
    restarted: list[str] = []
    for unit in bridges:
        ref = ServiceRef(unit.label, effects.uid)
        updated = retarget_bridge_plist(unit, python_bin=python_bin)
        effects.supervisor.install(UnitSpec(ref, unit.plist_path, updated, mode=unit.mode))
        _ = effects.supervisor.reload(
            ref,
            unit_path=unit.plist_path,
            timeout_s=_BRIDGE_RELOAD_TIMEOUT_S,
        )
        if not _wait_until(
            lambda r=ref: effects.supervisor.status(r).state is ServiceState.RUNNING,
            timeout_s=timeout_s,
            effects=effects,
        ):
            raise RuntimeError(f"bridge {unit.label} is not running after reload")
        restarted.append(unit.label)
    return tuple(restarted)


def _build_activate_spec(
    config: RootConfig,
    req: RootActivateRequest,
    *,
    release_id: str,
    commit_sha: str,
    effective_force: bool,
    uid: int,
) -> ActivateSpec:
    return ActivateSpec(
        release_id=release_id,
        commit_sha=commit_sha,
        host_home=str(config.host_home),
        config_path=str(config.config_path),
        user_home=str(config.user_home),
        uid=uid,
        port=config.local_port,
        browser_port=config.deploy.browser_port,
        web_port=config.deploy.web_port,
        host_label=config.deploy.host_label,
        web_label=config.deploy.web_label,
        deploy_label=f"io.meiva.root.{config.node}",
        plist_path=None,
        node_name=config.node,
        launch_agents_dir=str(config.agents_dir),
        drain_timeout_s=req.drain_timeout_s,
        health_timeout_s=req.health_timeout_s,
        web_health_timeout_s=req.web_health_timeout_s,
        keep_releases=config.deploy.keep_releases,
        force=effective_force,
        deploy=config.deploy,
        credentials_file=None if config.credentials_file is None else str(config.credentials_file),
        memory_search_uri=config.memory_search_uri,
    )


def _prune_old_bridge_releases(
    config: RootConfig,
    *,
    current_release: str | None,
    previous_release: str | None,
) -> None:
    protected = {name for name in (current_release, previous_release) if name is not None}
    _ = prune_bridge_releases(
        config.meiva_home,
        protected_names=protected,
        keep=config.deploy.keep_releases,
    )


def _maybe_remove_staging(layout: HostLayout, release_id: str) -> None:
    staging_path = layout.deploy_staging_dir / f"root-stage-{release_id}"
    if staging_path.exists():
        shutil.rmtree(staging_path, ignore_errors=True)


def _load_staged_release(
    config: RootConfig,
    layout: HostLayout,
    req: RootActivateRequest,
) -> tuple[str, str, tuple[BridgeUnit, ...], Path]:
    release_id = validate_release_id(req.release_id)
    release_dir = layout.releases_dir / release_id
    record = read_release_record(release_dir)
    if not release_dir.is_dir() or record is None:
        raise FileNotFoundError(f"Staged release not found: {release_dir}")
    bridges = discover_bridges(config.agents_dir) if req.include_bridges else ()
    bridge_python = bridge_release_python(config.meiva_home, release_id)
    if bridges and not bridge_python.is_file():
        raise FileNotFoundError(f"Staged bridge venv not found: {bridge_python}")
    return release_id, record.commit, bridges, bridge_python


def _noop_prune(_keep_releases: int, _layout: HostLayout) -> dict[str, list[str]]:
    return {"releases": [], "shared_pools": []}


def _run_host_activation(
    spec: ActivateSpec,
    effects: RootEffects,
) -> tuple[str, ...]:
    result, restarted_services = effects.activate_host(spec, effects)
    if result.status != "active":
        raise RuntimeError(result.message)
    return restarted_services


def activate_release(
    config: RootConfig,
    req: RootActivateRequest,
    *,
    effects: RootEffects,
) -> RootActivateReply:
    """Activate a staged release across harness, host/web/sidecars, and optional bridges."""
    layout = HostLayout(config.host_home)
    restarted_services: tuple[str, ...] = ()
    restarted_bridges: tuple[str, ...] = ()
    release_id = req.release_id
    try:
        release_id, commit_sha, bridges, bridge_python = _load_staged_release(config, layout, req)
        host_running = (
            effects.supervisor.status(ServiceRef(config.deploy.host_label, effects.uid)).state
            is ServiceState.RUNNING
        )
        effective_force = req.force or not host_running
        _switch_harness_current(config, commit_sha)
        spec = _build_activate_spec(
            config,
            req,
            release_id=release_id,
            commit_sha=commit_sha,
            effective_force=effective_force,
            uid=effects.uid,
        )
        host_effects = effects if req.prune else replace(effects, prune=_noop_prune)
        restarted_services = _run_host_activation(spec, host_effects)
        if bridges:
            restarted_bridges = _activate_bridges(
                bridges,
                python_bin=bridge_python,
                timeout_s=req.health_timeout_s,
                effects=effects,
            )
            if req.prune:
                _prune_old_bridge_releases(
                    config,
                    current_release=_link_name(layout.current_link),
                    previous_release=_link_name(layout.previous_link),
                )
        _maybe_remove_staging(layout, release_id)
    except Exception as exc:
        return RootActivateReply(
            node=config.node,
            ok=False,
            release_id=release_id,
            current_release=_link_name(layout.current_link),
            previous_release=_link_name(layout.previous_link),
            restarted_services=restarted_services,
            restarted_bridges=restarted_bridges,
            error=str(exc),
        )
    return RootActivateReply(
        node=config.node,
        ok=True,
        release_id=release_id,
        current_release=_link_name(layout.current_link),
        previous_release=_link_name(layout.previous_link),
        restarted_services=restarted_services,
        restarted_bridges=restarted_bridges,
    )


__all__ = [
    "ActivateHostFn",
    "RootEffects",
    "StageFn",
    "activate_release",
    "get_root_status",
    "start_services",
    "stop_services",
]
