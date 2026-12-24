"""Lifecycle operations executed by `meiva-root` via injected effects."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from base.api_contracts.host.health import HostHealth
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
    BesideCore,
    Clock,
    DeployResult,
    HealthProbe,
    HostLayout,
    HostUnits,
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
    remove_replaced,
    run_transient_update,
    validate_release_id,
)
from meiva_meta_harness.host_deploy.host_check import (
    host_health,
    require_serving,
    require_updated,
)

from .bridges import (
    BridgeUnit,
    DiscoveredBridges,
    bridge_release_python,
    discover_bridges,
    prune_bridge_releases,
    retarget_bridge_plist,
)
from .config import LiveConfig, RootConfig, read_bearer_token
from .staging import StageOutcome, StageSteps, render_release_units, stage_release

_log = logging.getLogger(__name__)
_POLL_INTERVAL_S = 0.25
_BRIDGE_RELOAD_TIMEOUT_S = 60.0

_UNIT_RELOAD_TIMEOUT_S = 60.0

StageFn = Callable[..., StageOutcome]
type RenderUnitsFn = Callable[[RootConfig, Path, SubprocessRunner], HostUnits]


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
    render_units: RenderUnitsFn = render_release_units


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


def _host_health(config: RootConfig, effects: RootEffects) -> HostHealth | None:
    return host_health(effects.probe_health, port=config.local_port, home=config.host_home)


def _host_services_down(config: RootConfig, effects: RootEffects) -> tuple[str, ...]:
    health = _host_health(config, effects)
    return ("host: it does not answer",) if health is None else health.services_down()


def _not_running(name: str, ref: ServiceRef, effects: RootEffects) -> tuple[str, ...]:
    running = effects.supervisor.status(ref).state is ServiceState.RUNNING
    return () if running else (f"{name}: it is not running",)


def _web_down(config: RootConfig, effects: RootEffects) -> tuple[str, ...]:
    if _web_health(config, effects):
        return ()
    return (f"web: it does not serve /login on port {config.deploy.web_port}",)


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
    found = discover_bridges(config.agents_dir)
    bridges = tuple(_service_state(unit.label, unit.label, effects=effects) for unit in found.units)
    host = _host_health(config, effects)
    web_healthy = "web" in services_map and _web_health(config, effects)
    degraded = [
        f"{one.name}: it is not running"
        for one in (*services, *bridges)
        if not one.running and one.name not in {"host", "web"}
    ]
    degraded += found.unreadable
    if host is not None:
        degraded += [*host.services_down(), *host.agents_left_out()]
    return RootStatusReply(
        node=config.node,
        root_pid=root_pid,
        root_sha=root_sha,
        current_release=_link_name(layout.current_link),
        previous_release=_link_name(layout.previous_link),
        host_healthy=host is not None,
        web_healthy=web_healthy,
        services=services,
        bridges=bridges,
        degraded=tuple(degraded),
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
        bridges = discover_bridges(config.agents_dir).units if req.include_bridges else ()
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


def _start_unit(unit: UnitSpec, effects: RootEffects) -> None:
    """Make a service that does not run run `unit`; one that runs is left alone. launchd keeps the
    definition a job was loaded with, so the job is loaded anew."""
    if effects.supervisor.status(unit.service).state is ServiceState.RUNNING:
        return
    effects.supervisor.install(unit)
    _ = effects.supervisor.reload(
        unit.service, unit_path=unit.path, timeout_s=_UNIT_RELOAD_TIMEOUT_S
    )


def _start_host(
    unit: UnitSpec, config: RootConfig, *, timeout_s: float, effects: RootEffects
) -> None:
    _start_unit(unit, effects)
    if not _wait_until(
        lambda: _host_health(config, effects) is not None, timeout_s=timeout_s, effects=effects
    ):
        raise RuntimeError("host health probe failed after start")


def _start_order(units: Mapping[str, UnitSpec]) -> list[str]:
    beside = [kind for kind in units if kind not in {"host", "web"}]
    return ["host", *beside, *(["web"] if "web" in units else [])]


def _current_release(config: RootConfig) -> Path:
    release = read_symlink_target(HostLayout(config.host_home).current_link)
    if release is None:
        raise RuntimeError("no release is active on this host; run `meiva update`")
    return release


def _runs_as_defined(unit: UnitSpec, label: str) -> bool:
    try:
        return unit.service.label == label and unit.path.read_bytes() == unit.content
    except OSError:
        return False


# meiva:note
# A start never touches a service that runs, so it cannot give it other settings. Going on beside it
# would leave a host that is partly on the old and partly on the new `host.json`, with nobody told.
def _require_no_other_settings(
    running: RootConfig,
    config: RootConfig,
    installed: Mapping[str, str],
    units: Mapping[str, UnitSpec],
    effects: RootEffects,
) -> None:
    others = [
        kind
        for kind, label in installed.items()
        if effects.supervisor.status(ServiceRef(label, effects.uid)).state is ServiceState.RUNNING
        and not (
            kind in units
            and _runs_as_defined(units[kind], label)
            and (kind != "host" or running.local_port == config.local_port)
        )
    ]
    if others:
        raise RuntimeError(
            f"{', '.join(others)}: running with other settings than host.json has now; "
            "run `meiva stop`, then `meiva start`"
        )


def start_services(
    live: LiveConfig,
    req: RootLifecycleRequest,
    *,
    effects: RootEffects,
) -> RootLifecycleReply:
    """Start the Host, then sidecars, web and optional bridges, as the active release makes them from
    `host.json` now. It fails when the Host's core does not serve; what else does not work is in
    `degraded`."""
    started: list[str] = []
    beside = BesideCore(effects.monotonic, effects.sleep)
    try:
        config = live.wanted()
        made = effects.render_units(config, _current_release(config), effects.run_subprocess)
        units = made.specs(config.agents_dir, uid=effects.uid)
        installed = _discover_services(live.running)
        made_now = {kind: name for kind, name in installed.items() if kind not in made.problems}
        _require_no_other_settings(live.running, config, made_now, units, effects)
        live.running = config
        made.install_launchers(HostLayout(config.host_home))
        _ = remove_replaced(
            installed,
            made,
            agents_dir=config.agents_dir,
            uid=effects.uid,
            supervisor=effects.supervisor,
            beside=beside,
        )
        for kind in _start_order(units):
            unit = units[kind]
            if kind == "host":
                _start_host(unit, config, timeout_s=req.health_timeout_s, effects=effects)
                beside.expect("host", partial(_host_services_down, config, effects))
                started.append(unit.service.label)
                continue
            with beside.step(kind):
                _start_unit(unit, effects)
                started.append(unit.service.label)
                beside.expect(
                    kind,
                    partial(_web_down, config, effects)
                    if kind == "web"
                    else partial(_not_running, kind, unit.service, effects),
                )
        found = discover_bridges(config.agents_dir) if req.include_bridges else DiscoveredBridges()
        for bridge in found.units:
            with beside.step(bridge.label):
                ref = ServiceRef(bridge.label, effects.uid)
                effects.supervisor.start(ref, unit_path=bridge.plist_path)
                started.append(bridge.label)
                beside.expect(bridge.label, partial(_not_running, bridge.label, ref, effects))
        waited = beside.settle(req.web_health_timeout_s)
        serving = require_serving(_host_health(config, effects))
        degraded = (
            *made.problem_lines(),
            *found.unreadable,
            *waited,
            *serving.agents_left_out(),
        )
    except Exception as exc:
        return RootLifecycleReply(
            node=live.running.node,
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
        degraded=degraded,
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
    beside: BesideCore,
    *,
    python_bin: Path,
    effects: RootEffects,
) -> tuple[str, ...]:
    restarted: list[str] = []
    for unit in bridges:
        ref = ServiceRef(unit.label, effects.uid)
        with beside.step(unit.label):
            if not python_bin.is_file():
                raise FileNotFoundError(f"Staged bridge venv not found: {python_bin}")
            updated = retarget_bridge_plist(unit, python_bin=python_bin)
            effects.supervisor.install(UnitSpec(ref, unit.plist_path, updated, mode=unit.mode))
            _ = effects.supervisor.reload(
                ref,
                unit_path=unit.plist_path,
                timeout_s=_BRIDGE_RELOAD_TIMEOUT_S,
            )
            restarted.append(unit.label)
            beside.expect(unit.label, partial(_not_running, unit.label, ref, effects))
    return tuple(restarted)


def _build_activate_spec(
    running: RootConfig,
    config: RootConfig,
    req: RootActivateRequest,
    *,
    release_id: str,
    commit_sha: str,
    units: HostUnits,
    effective_force: bool,
    uid: int,
) -> ActivateSpec:
    return ActivateSpec(
        release_id=release_id,
        commit_sha=commit_sha,
        host_home=str(config.host_home),
        user_home=str(config.user_home),
        uid=uid,
        port=config.local_port,
        web_port=config.deploy.web_port,
        units=units,
        installed=_discover_services(running),
        running_port=running.local_port,
        launch_agents_dir=str(config.agents_dir),
        drain_timeout_s=req.drain_timeout_s,
        health_timeout_s=req.health_timeout_s,
        web_health_timeout_s=req.web_health_timeout_s,
        keep_releases=config.deploy.keep_releases,
        force=effective_force,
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
    layout: HostLayout,
    req: RootActivateRequest,
) -> tuple[str, str]:
    release_id = validate_release_id(req.release_id)
    release_dir = layout.releases_dir / release_id
    record = read_release_record(release_dir)
    if not release_dir.is_dir() or record is None:
        raise FileNotFoundError(f"Staged release not found: {release_dir}")
    return release_id, record.commit


def _run_host_activation(
    live: LiveConfig,
    config: RootConfig,
    spec: ActivateSpec,
    effects: RootEffects,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The services restarted, and what of them does not work."""
    result, restarted_services = effects.activate_host(spec, effects)
    if restarted_services:
        live.running = config
    if result.status != "active":
        raise RuntimeError(result.message)
    return restarted_services, result.degraded


def activate_release(
    live: LiveConfig,
    req: RootActivateRequest,
    *,
    effects: RootEffects,
) -> RootActivateReply:
    """Activate a staged release across harness, host/web/sidecars, and optional bridges."""
    layout = HostLayout(live.running.host_home)
    restarted_services: tuple[str, ...] = ()
    restarted_bridges: tuple[str, ...] = ()
    beside = BesideCore(effects.monotonic, effects.sleep)
    release_id = req.release_id
    try:
        release_id, commit_sha = _load_staged_release(layout, req)
        config = live.wanted()
        units = effects.render_units(
            config, layout.releases_dir / release_id, effects.run_subprocess
        )
        found = discover_bridges(config.agents_dir) if req.include_bridges else DiscoveredBridges()
        host_running = (
            effects.supervisor.status(ServiceRef(live.running.deploy.host_label, effects.uid)).state
            is ServiceState.RUNNING
        )
        effective_force = req.force or not host_running
        _switch_harness_current(config, commit_sha)
        spec = _build_activate_spec(
            live.running,
            config,
            req,
            release_id=release_id,
            commit_sha=commit_sha,
            units=units,
            effective_force=effective_force,
            uid=effects.uid,
        )
        restarted_services, degraded = _run_host_activation(live, config, spec, effects)
        degraded = (*degraded, *found.unreadable)
        if found.units:
            restarted_bridges = _activate_bridges(
                found.units,
                beside,
                python_bin=bridge_release_python(config.meiva_home, release_id),
                effects=effects,
            )
            with beside.step("removing old bridge releases"):
                _prune_old_bridge_releases(
                    config,
                    current_release=_link_name(layout.current_link),
                    previous_release=_link_name(layout.previous_link),
                )
            degraded = (*degraded, *beside.settle(req.web_health_timeout_s))
            _ = require_updated(_host_health(config, effects), commit_sha)
        _maybe_remove_staging(layout, release_id)
    except Exception as exc:
        return RootActivateReply(
            node=live.running.node,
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
        degraded=degraded,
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
