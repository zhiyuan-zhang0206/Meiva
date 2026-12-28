"""Lifecycle operations executed by `meiva-root` via injected effects."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from functools import partial
from pathlib import Path

from base.api_contracts.host.root import (
    RootActivateReply,
    RootActivateRequest,
    RootLifecycleReply,
    RootLifecycleRequest,
    RootStatusReply,
)
from base.host.env.processes import ProcessHomes
from base.native_process.loaded_commit import read_release_record
from meiva_meta_harness.host.net.peer_exchange import (
    HOST_QUIESCE_PATH,
    HostQuiesceReply,
    HostQuiesceRequest,
)
from meiva_meta_harness.host.system.process_supervisor import (
    ServiceRef,
    ServiceState,
    UnitSpec,
)
from meiva_meta_harness.host_deploy import (
    ActivateSpec,
    BesideCore,
    DeployResult,
    HostLayout,
    InstalledServices,
    atomic_symlink,
    clear_last_stop,
    elapsed_seconds,
    read_last_stop,
    read_symlink_target,
    remove_replaced,
    uses_permissions_launcher,
    validate_release_id,
)
from meiva_meta_harness.host_deploy.host_check import require_release, require_updated

from .bridges import (
    BridgeUnit,
    DiscoveredBridges,
    bridge_release_python,
    discover_bridges,
    retarget_bridge_plist,
)
from .config import RootHost, read_bearer_token
from .deploy_metrics import (
    DrainOutcome,
    record_bridge_activation_metrics,
    record_start_metrics,
    record_stop_metrics,
)
from .lifecycle_units import (
    ActivateHostFn as ActivateHostFn,
)
from .lifecycle_units import (
    PreparedRelease,
    answering,
    current_release,
    find_installed_services,
    harness_release,
    host_health,
    host_services_down,
    installed_web_port,
    link_name,
    not_running,
    prepare_release,
    release_commit,
    require_nothing_at_odds,
    runs_another_release,
    service_state,
    wait_until,
    web_down,
    web_healthy,
)
from .lifecycle_units import (
    RootEffects as RootEffects,
)
from .lifecycle_units import (
    StageFn as StageFn,
)

_log = logging.getLogger(__name__)


def _host_state(
    host: RootHost, installed: InstalledServices, release: Path | None, effects: RootEffects
) -> tuple[bool, tuple[str, ...]]:
    """Whether the active release's Host serves, and what the one that answers says is wrong."""
    for one in installed.hosts():
        health = host_health(host, one.service, effects)
        if health is not None:
            break
    else:
        return False, ()
    said = (*health.services_down(), *health.agents_left_out())
    if release is None:
        return False, said
    try:
        _ = require_release(health, release_commit(release))
    except RuntimeError as error:
        return False, (f"host: {error}", *said)
    return True, said


def get_root_status(
    host: RootHost,
    *,
    effects: RootEffects,
    root_pid: int,
    root_sha: str | None,
) -> RootStatusReply:
    """Inspect release links, supervised services, bridges, and local health endpoints."""
    layout = HostLayout(host.host_home)
    release = read_symlink_target(layout.current_link)
    installed = find_installed_services(host, effects)
    services = tuple(
        service_state(one.kind, one.service, effects=effects) for one in installed.services
    )
    found = discover_bridges(host.agents_dir)
    bridges = tuple(
        service_state(unit.label, ServiceRef(unit.label, effects.uid), effects=effects)
        for unit in found.units
    )
    degraded = [
        f"{one.name}: it is not running"
        for one in (*services, *bridges)
        if not one.running and one.name not in {"host", "web"}
    ]
    if release is not None:
        for one in installed.services:
            if one.kind != "host":
                degraded += runs_another_release(one, release, effects)
    degraded += found.unreadable
    host_healthy, said = _host_state(host, installed, release, effects)
    return RootStatusReply(
        node=host.node,
        root_pid=root_pid,
        root_sha=root_sha,
        current_release=link_name(layout.current_link),
        previous_release=link_name(layout.previous_link),
        host_healthy=host_healthy,
        web_healthy=release is not None
        and any(
            web_healthy(one.service, installed_web_port(one), release, effects)
            for one in installed.services
            if one.kind == "web"
        ),
        services=services,
        bridges=bridges,
        degraded=(*degraded, *said),
    )


def _drain_host_if_running(
    host: RootHost,
    service: ServiceRef,
    *,
    timeout_s: float,
    effects: RootEffects,
) -> DrainOutcome:
    """Have the Host end its turns. One that cannot be asked is stopped all the same, and named."""
    if timeout_s <= 0:
        return DrainOutcome()
    state = effects.supervisor.status(service).state
    if state is ServiceState.UNKNOWN:
        _log.warning("whether %s runs is unknown; it is stopped without waiting", service.label)
        unknown = "host: it was stopped without waiting for its turns, because its state is unknown"
        return DrainOutcome(degraded=(unknown,))
    if state is not ServiceState.RUNNING:
        return DrainOutcome()
    unasked = "host: it was stopped without waiting for its turns, because it did not answer"
    started_at = effects.clock()
    t_quiesce = effects.monotonic()
    found = answering(host, service, effects)
    if found is None:
        _log.warning("%s does not answer and is stopped without waiting", service.label)
        return DrainOutcome(degraded=(unasked,))
    token = read_bearer_token(host.host_home)
    if token is None:
        raise RuntimeError("meiva.token unavailable for host quiesce")
    url = f"http://127.0.0.1:{found.port}{HOST_QUIESCE_PATH}"
    body = HostQuiesceRequest(timeout_s=timeout_s).model_dump(mode="json", exclude_defaults=True)
    try:
        status, reply_raw = effects.http_post(url, body, token, timeout_s + 5.0)
    except OSError as exc:
        _log.warning("Host quiesce connection failed before stop; proceeding to stop: %s", exc)
        return DrainOutcome(degraded=(unasked,))
    if status != 200:
        raise RuntimeError(f"host quiesce rejected (HTTP {status})")
    reply = HostQuiesceReply.model_validate(reply_raw)
    if not reply.ok or not reply.quiescing:
        raise RuntimeError("host did not enter quiesce")
    return DrainOutcome(
        quiesced=True,
        started_at=started_at,
        elapsed_s=elapsed_seconds(t_quiesce, effects.monotonic()),
        drained=reply.drained,
        remaining_turns=reply.running_turns,
    )


def _stop_order(
    installed: InstalledServices, bridges: tuple[BridgeUnit, ...], uid: int
) -> list[ServiceRef]:
    beside = [one.service for one in installed.services if one.kind != "host"]
    hosts = [one.service for one in installed.hosts()]
    return [*(ServiceRef(unit.label, uid) for unit in bridges), *beside, *hosts]


def stop_services(
    host: RootHost,
    req: RootLifecycleRequest,
    *,
    effects: RootEffects,
) -> RootLifecycleReply:
    """Drain host if running, then stop bridges, web, sidecars, and host; root stays up."""
    stopped: list[str] = []
    degraded: list[str] = []
    drain_outcomes: list[DrainOutcome] = []
    t_stop_start = effects.monotonic()
    layout = HostLayout(host.host_home)
    try:
        installed = find_installed_services(host, effects)
        found = discover_bridges(host.agents_dir) if req.include_bridges else DiscoveredBridges()
        for one in installed.hosts():
            outcome = _drain_host_if_running(
                host, one.service, timeout_s=req.drain_timeout_s, effects=effects
            )
            drain_outcomes.append(outcome)
            degraded += outcome.degraded
        for service in _stop_order(installed, found.units, effects.uid):
            effects.supervisor.stop(service)
            stopped.append(service.label)
        degraded += found.unreadable
        degraded += [
            f"{service.label}: it runs, and its definition does not say whether it is of this Host"
            for service in installed.unreadable
            if effects.supervisor.status(service).state is ServiceState.RUNNING
        ]
    except Exception as exc:
        return RootLifecycleReply(
            node=host.node,
            ok=False,
            action="stop",
            stopped_or_started=tuple(stopped),
            error=str(exc),
        )
    record_stop_metrics(
        node=host.node,
        layout=layout,
        drain_outcomes=drain_outcomes,
        stopped_at=effects.clock(),
        stop_total_s=elapsed_seconds(t_stop_start, effects.monotonic()),
        previous_release=link_name(layout.current_link),
    )
    return RootLifecycleReply(
        node=host.node,
        ok=True,
        action="stop",
        stopped_or_started=tuple(stopped),
        degraded=tuple(degraded),
    )


def _start_unit(unit: UnitSpec, effects: RootEffects) -> None:
    """Make a service that does not run run `unit`; one that runs is left alone."""
    if effects.supervisor.status(unit.service).state is not ServiceState.RUNNING:
        _ = effects.supervisor.reload(unit)


def _start_host(
    host: RootHost, unit: UnitSpec, commit: str, *, timeout_s: float, effects: RootEffects
) -> None:
    _start_unit(unit, effects)
    if not wait_until(
        lambda: answering(host, unit.service, effects) is not None,
        timeout_s=timeout_s,
        effects=effects,
    ):
        raise RuntimeError("host health probe failed after start")
    _ = require_release(host_health(host, unit.service, effects), commit)


def _start_order(units: Mapping[str, UnitSpec]) -> list[str]:
    beside = [kind for kind in units if kind not in {"host", "web"}]
    return ["host", *beside, *(["web"] if "web" in units else [])]


def _converge_helper(
    host: RootHost, read: PreparedRelease, release: Path, effects: RootEffects
) -> None:
    config = read.config
    result = effects.converge_helper(
        release,
        homes=ProcessHomes(config.user_home, config.host_home, config.meiva_home),
        agents_dir=host.agents_dir,
        supervisor=effects.supervisor,
        path_env=config.deploy.extra_path,
        network=config.deploy.env,
        run_subprocess=effects.run_subprocess,
    )
    if isinstance(result, str):
        failure = RuntimeError(result)
        raise failure


def _start_units_and_bridges(
    host: RootHost,
    read: PreparedRelease,
    release: Path,
    commit: str,
    req: RootLifecycleRequest,
    *,
    beside: BesideCore,
    started: list[str],
    timings: dict[str, float],
    effects: RootEffects,
) -> tuple[datetime, datetime, tuple[str, ...]]:
    config = read.config
    units = read.units.specs(host.agents_dir, uid=effects.uid)
    core = units["host"].service
    wrapped = uses_permissions_launcher(units["host"].content)
    if wrapped:
        _converge_helper(host, read, release, effects)
    t_host = effects.monotonic()
    _start_host(host, units["host"], commit, timeout_s=req.health_timeout_s, effects=effects)
    read.settings.require_used_by(answering(host, core, effects))
    wall_host_ready = effects.clock()
    timings["start_host_s"] = elapsed_seconds(t_host, effects.monotonic())
    beside.expect("host", partial(host_services_down, host, core, effects))
    started.append(core.label)
    t_beside = effects.monotonic()
    if not wrapped:
        with beside.step("permissions-helper"):
            _converge_helper(host, read, release, effects)
    for kind in _start_order(units)[1:]:
        unit = units[kind]
        with beside.step(kind):
            _start_unit(unit, effects)
            started.append(unit.service.label)
            beside.expect(
                kind,
                partial(web_down, unit.service, config.deploy.web_port, release, effects)
                if kind == "web"
                else partial(not_running, kind, unit.service, effects),
            )
    found = discover_bridges(host.agents_dir) if req.include_bridges else DiscoveredBridges()
    if found.units:
        t_bridges = effects.monotonic()
        for bridge in found.units:
            with beside.step(bridge.label):
                ref = ServiceRef(bridge.label, effects.uid)
                effects.supervisor.start(ref, unit_path=bridge.plist_path)
                started.append(bridge.label)
                beside.expect(bridge.label, partial(not_running, bridge.label, ref, effects))
        timings["bridges_s"] = elapsed_seconds(t_bridges, effects.monotonic())
    waited = beside.settle(req.web_health_timeout_s)
    t_services_ready = effects.monotonic()
    wall_services_ready = effects.clock()
    timings["start_beside_s"] = elapsed_seconds(t_beside, t_services_ready)
    serving = require_release(host_health(host, core, effects), commit)
    degraded = (
        *read.units.problem_lines(),
        *found.unreadable,
        *waited,
        *serving.agents_left_out(),
    )
    return wall_host_ready, wall_services_ready, degraded


def start_services(
    host: RootHost,
    req: RootLifecycleRequest,
    *,
    effects: RootEffects,
) -> RootLifecycleReply:
    """Start the Host, then sidecars, web and optional bridges, as the active release makes them from
    `host.json` now. It fails unless the Host of that release serves; what else does not work is in
    `degraded`."""
    started: list[str] = []
    beside = BesideCore(effects.monotonic, effects.sleep)
    layout = HostLayout(host.host_home)
    t_start = effects.monotonic()
    wall_started_at = effects.clock()
    last_stop = read_last_stop(layout)
    timings: dict[str, float] = {}
    try:
        release = current_release(layout)
        commit = release_commit(release)
        read = prepare_release(release, host, effects)
        require_nothing_at_odds(
            host, read.config, read.units, read.installed, release=release, effects=effects
        )
        with beside.step("harness"):
            harness = harness_release(read.config, commit)
            if harness is not None:
                atomic_symlink(harness.parent.parent / "current", harness)
        read.units.install_launchers(layout)
        _ = remove_replaced(
            read.installed, read.units, supervisor=effects.supervisor, beside=beside
        )
        wall_host_ready, wall_services_ready, degraded = _start_units_and_bridges(
            host,
            read,
            release,
            commit,
            req,
            beside=beside,
            started=started,
            timings=timings,
            effects=effects,
        )
        timings["total_s"] = elapsed_seconds(t_start, effects.monotonic())
    except Exception as exc:
        return RootLifecycleReply(
            node=host.node,
            ok=False,
            action="start",
            stopped_or_started=tuple(started),
            error=str(exc),
        )
    record_start_metrics(
        node=host.node,
        layout=layout,
        release_id=release.name,
        last_stop=last_stop,
        wall_started_at=wall_started_at,
        wall_host_ready=wall_host_ready,
        wall_services_ready=wall_services_ready,
        timings=timings,
    )
    return RootLifecycleReply(
        node=host.node,
        ok=True,
        action="start",
        stopped_or_started=tuple(started),
        degraded=degraded,
    )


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
            _ = effects.supervisor.reload(
                UnitSpec(ref, unit.plist_path, updated, mode=unit.mode),
            )
            restarted.append(unit.label)
            beside.expect(unit.label, partial(not_running, unit.label, ref, effects))
    return tuple(restarted)


def _build_activate_spec(
    made: PreparedRelease,
    req: RootActivateRequest,
    *,
    release_id: str,
    commit_sha: str,
    uid: int,
) -> ActivateSpec:
    config = made.config
    return ActivateSpec(
        release_id=release_id,
        commit_sha=commit_sha,
        host_home=str(config.host_home),
        user_home=str(config.user_home),
        uid=uid,
        deploy=config.deploy,
        units=made.units,
        installed=made.installed,
        settings=made.settings,
        harness_release=harness_release(config, commit_sha),
        launch_agents_dir=str(config.agents_dir),
        drain_timeout_s=req.drain_timeout_s,
        health_timeout_s=req.health_timeout_s,
        web_health_timeout_s=req.web_health_timeout_s,
        force=req.force,
    )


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


def _active(result: DeployResult) -> DeployResult:
    if result.status != "active":
        raise RuntimeError(result.message)
    return result


def activate_release(
    host: RootHost,
    req: RootActivateRequest,
    *,
    effects: RootEffects,
) -> RootActivateReply:
    """Activate a staged release across harness, host/web/sidecars, and optional bridges."""
    layout = HostLayout(host.host_home)
    restarted_services: tuple[str, ...] = ()
    restarted_bridges: tuple[str, ...] = ()
    beside = BesideCore(effects.monotonic, effects.sleep)
    release_id = req.release_id
    t_act_start = effects.monotonic()
    last_stop = read_last_stop(layout)
    try:
        release_id, commit_sha = _load_staged_release(layout, req)
        made = prepare_release(layout.releases_dir / release_id, host, effects)
        config = made.config
        found = discover_bridges(host.agents_dir) if req.include_bridges else DiscoveredBridges()
        spec = _build_activate_spec(
            made,
            req,
            release_id=release_id,
            commit_sha=commit_sha,
            uid=effects.uid,
        )
        result, restarted_services = effects.activate_host(spec, effects)
        degraded = _active(result).degraded
        degraded = (*degraded, *found.unreadable)
        if found.units:
            t_bridges = effects.monotonic()
            restarted_bridges = _activate_bridges(
                found.units,
                beside,
                python_bin=bridge_release_python(config.meiva_home, release_id),
                effects=effects,
            )
            degraded = (*degraded, *beside.settle(req.web_health_timeout_s))
            core = ServiceRef(config.deploy.host_label, effects.uid)
            _ = require_updated(host_health(host, core, effects), commit_sha)
            t_bridges_end = effects.monotonic()
            record_bridge_activation_metrics(
                layout,
                release_id=release_id,
                bridges_s=elapsed_seconds(t_bridges, t_bridges_end),
                total_s=elapsed_seconds(t_act_start, t_bridges_end),
                last_stop=last_stop,
                wall_bridges_end=effects.clock(),
            )
        clear_last_stop(layout)
    except Exception as exc:
        return RootActivateReply(
            node=host.node,
            ok=False,
            release_id=release_id,
            current_release=link_name(layout.current_link),
            previous_release=link_name(layout.previous_link),
            restarted_services=restarted_services,
            restarted_bridges=restarted_bridges,
            error=str(exc),
        )
    return RootActivateReply(
        node=host.node,
        ok=True,
        release_id=release_id,
        current_release=link_name(layout.current_link),
        previous_release=link_name(layout.previous_link),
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
