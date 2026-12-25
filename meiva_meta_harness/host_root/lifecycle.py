"""Lifecycle operations executed by `meiva-root` via injected effects."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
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
    InstalledService,
    InstalledServices,
    Monotonic,
    PruneFn,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    atomic_symlink,
    clear_last_stop,
    elapsed_seconds,
    find_installed,
    parse_definition,
    process_release,
    prune_superseded,
    read_deploy_status,
    read_last_stop,
    read_symlink_target,
    remove_replaced,
    require_free_labels,
    resolve_host_config_path,
    run_transient_update,
    service_arguments,
    validate_release_id,
    web_serves_release,
)
from meiva_meta_harness.host_deploy.host_check import (
    AnsweringHost,
    SettingsRead,
    answering_host,
    require_release,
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
from .config import RootConfig, RootHost, read_bearer_token
from .deploy_metrics import (
    DrainOutcome,
    record_bridge_activation_metrics,
    record_start_metrics,
    record_stop_metrics,
)
from .staging import StageOutcome, StageSteps, render_release_units, stage_release

_log = logging.getLogger(__name__)
_POLL_INTERVAL_S = 0.25
_LAUNCH_TIMEOUT_S = 5.0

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


def _service_state(name: str, service: ServiceRef, *, effects: RootEffects) -> RootServiceState:
    st = effects.supervisor.status(service)
    return RootServiceState(
        name=name,
        label=service.label,
        running=st.state is ServiceState.RUNNING,
        pid=st.pid,
    )


def _link_name(link: Path) -> str | None:
    target = read_symlink_target(link)
    return None if target is None else target.name


def _find_installed(host: RootHost, effects: RootEffects) -> InstalledServices:
    return find_installed(host.agents_dir, host.host_home, uid=effects.uid)


def _answering(host: RootHost, service: ServiceRef, effects: RootEffects) -> AnsweringHost | None:
    return answering_host(
        effects.supervisor.status(service).pid,
        home=host.host_home,
        run_subprocess=effects.run_subprocess,
        probe=effects.probe_health,
    )


def _host_health(host: RootHost, service: ServiceRef, effects: RootEffects) -> HostHealth | None:
    answering = _answering(host, service, effects)
    return None if answering is None else answering.health


def _host_services_down(
    host: RootHost, service: ServiceRef, effects: RootEffects
) -> tuple[str, ...]:
    health = _host_health(host, service, effects)
    return ("host: it does not answer",) if health is None else health.services_down()


def _not_running(name: str, ref: ServiceRef, effects: RootEffects) -> tuple[str, ...]:
    running = effects.supervisor.status(ref).state is ServiceState.RUNNING
    return () if running else (f"{name}: it is not running",)


def _web_healthy(service: ServiceRef, port: int, release: Path, effects: RootEffects) -> bool:
    return web_serves_release(
        service,
        supervisor=effects.supervisor,
        port=port,
        release=release,
        run_subprocess=effects.run_subprocess,
        probe_url=effects.probe_url,
    )


def _web_down(
    service: ServiceRef, port: int, release: Path, effects: RootEffects
) -> tuple[str, ...]:
    if _web_healthy(service, port, release, effects):
        return ()
    return (f"web: it does not serve /login from {release.name} on port {port}",)


def _wait_until(predicate: Callable[[], bool], *, timeout_s: float, effects: RootEffects) -> bool:
    deadline = effects.monotonic() + max(0.0, timeout_s)
    while not predicate():
        if effects.monotonic() >= deadline:
            return False
        effects.sleep(_POLL_INTERVAL_S)
    return True


def _installed_web_port(web: InstalledService) -> int:
    arguments = service_arguments(web.definition)
    return int(arguments[arguments.index("--port") + 1])


def _release_commit(release: Path) -> str:
    record = read_release_record(release)
    if record is None:
        raise RuntimeError(f"{release.name} does not say of which commit it is")
    return record.commit


def _runs_another_release(
    one: InstalledService, release: Path, effects: RootEffects
) -> tuple[str, ...]:
    pid = effects.supervisor.status(one.service).pid
    runs = None if pid is None else process_release(pid, release.parent, effects.run_subprocess)
    if runs in {None, release.name}:
        return ()
    return (f"{one.kind}: it runs {runs}, not {release.name}",)


def _host_state(
    host: RootHost, installed: InstalledServices, release: Path | None, effects: RootEffects
) -> tuple[bool, tuple[str, ...]]:
    """Whether the active release's Host serves, and what the one that answers says is wrong."""
    for one in installed.hosts():
        health = _host_health(host, one.service, effects)
        if health is not None:
            break
    else:
        return False, ()
    said = (*health.services_down(), *health.agents_left_out())
    if release is None:
        return False, said
    try:
        _ = require_release(health, _release_commit(release))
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
    installed = _find_installed(host, effects)
    services = tuple(
        _service_state(one.kind, one.service, effects=effects) for one in installed.services
    )
    found = discover_bridges(host.agents_dir)
    bridges = tuple(
        _service_state(unit.label, ServiceRef(unit.label, effects.uid), effects=effects)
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
                degraded += _runs_another_release(one, release, effects)
    degraded += found.unreadable
    host_healthy, said = _host_state(host, installed, release, effects)
    return RootStatusReply(
        node=host.node,
        root_pid=root_pid,
        root_sha=root_sha,
        current_release=_link_name(layout.current_link),
        previous_release=_link_name(layout.previous_link),
        host_healthy=host_healthy,
        web_healthy=release is not None
        and any(
            _web_healthy(one.service, _installed_web_port(one), release, effects)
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
    if timeout_s <= 0 or effects.supervisor.status(service).state is not ServiceState.RUNNING:
        return DrainOutcome()
    unasked = "host: it was stopped without waiting for its turns, because it did not answer"
    started_at = effects.clock()
    t_quiesce = effects.monotonic()
    answering = _answering(host, service, effects)
    if answering is None:
        _log.warning("%s does not answer and is stopped without waiting", service.label)
        return DrainOutcome(degraded=(unasked,))
    token = read_bearer_token(host.host_home)
    if token is None:
        raise RuntimeError("meiva.token unavailable for host quiesce")
    url = f"http://127.0.0.1:{answering.port}{HOST_QUIESCE_PATH}"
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
        installed = _find_installed(host, effects)
        bridges = discover_bridges(host.agents_dir).units if req.include_bridges else ()
        for one in installed.hosts():
            outcome = _drain_host_if_running(
                host, one.service, timeout_s=req.drain_timeout_s, effects=effects
            )
            drain_outcomes.append(outcome)
            degraded += outcome.degraded
        for service in _stop_order(installed, bridges, effects.uid):
            effects.supervisor.stop(service)
            stopped.append(service.label)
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
        previous_release=_link_name(layout.current_link),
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
    if not _wait_until(
        lambda: _answering(host, unit.service, effects) is not None,
        timeout_s=timeout_s,
        effects=effects,
    ):
        raise RuntimeError("host health probe failed after start")
    _ = require_release(_host_health(host, unit.service, effects), commit)


def _start_order(units: Mapping[str, UnitSpec]) -> list[str]:
    beside = [kind for kind in units if kind not in {"host", "web"}]
    return ["host", *beside, *(["web"] if "web" in units else [])]


def _current_release(layout: HostLayout) -> Path:
    release = read_symlink_target(layout.current_link)
    if release is None:
        raise RuntimeError("no release is active on this host; run `meiva update`")
    return release


def _running_release(
    service: ServiceRef, releases_dir: Path, effects: RootEffects
) -> tuple[bool, str | None]:
    """Whether a service runs, and from which release. One that was only just started is given a
    moment, until its launch script has chosen the release."""
    pid: int | None = None
    release: str | None = None

    def known() -> bool:
        nonlocal pid, release
        pid = effects.supervisor.status(service).pid
        release = (
            None if pid is None else process_release(pid, releases_dir, effects.run_subprocess)
        )
        return pid is None or release is not None

    _ = _wait_until(known, timeout_s=_LAUNCH_TIMEOUT_S, effects=effects)
    return pid is not None, release


def _at_odds(
    host: RootHost,
    one: InstalledService,
    unit: UnitSpec | None,
    *,
    port: int,
    release: Path,
    effects: RootEffects,
) -> str | None:
    """Why a running service is not what this start would make it; None when it is, or is down."""
    running, runs = _running_release(one.service, release.parent, effects)
    if not running:
        return None
    answering = _answering(host, one.service, effects) if one.kind == "host" else None
    if (
        unit is None
        or unit.service != one.service
        or parse_definition(unit.content) != one.definition
        or (answering is not None and answering.port != port)
    ):
        return "it runs with other settings than host.json has now"
    if runs != release.name:
        return f"it runs {runs or 'an unknown release'}, not {release.name}"
    if answering is not None and answering.health.quiescing:
        return "it starts no new turns, because it was asked to stop"
    return None


# meiva:note
# A start never touches a service that runs, so it cannot give it other settings or another release.
# Going on beside it would leave a host that is partly the one and partly the other, and calling that
# a success would hide a stop or an update that was interrupted.
def _require_nothing_at_odds(
    host: RootHost,
    config: RootConfig,
    made: HostUnits,
    installed: InstalledServices,
    *,
    release: Path,
    effects: RootEffects,
) -> None:
    units = made.specs(host.agents_dir, uid=effects.uid)
    found: list[str] = []
    for one in installed.services:
        if one.kind in made.problems:
            continue
        why = _at_odds(
            host,
            one,
            units.get(one.kind),
            port=config.local_port,
            release=release,
            effects=effects,
        )
        if why is not None:
            found.append(f"{one.kind}: {why}")
    if found:
        raise RuntimeError(f"{'; '.join(found)}. Run `meiva stop`, then `meiva start`")


@dataclass(frozen=True, slots=True)
class _Made:
    """What one operation goes by from its first step to its last."""

    settings: SettingsRead
    config: RootConfig
    units: HostUnits
    installed: InstalledServices


def _made_by(release: Path, host: RootHost, effects: RootEffects) -> _Made:
    """The settings, the services that `release` makes of them, and those installed now. Raises
    before anything is changed when they cannot be installed here."""
    path = resolve_host_config_path(host.host_home)
    before = path.read_bytes()
    config = host.wanted()
    made = effects.render_units(config, release, effects.run_subprocess)
    if path.read_bytes() != before:
        raise RuntimeError("host.json was edited while it was read; run this again")
    units = made.specs(host.agents_dir, uid=effects.uid)
    if units["host"].service.label != config.deploy.host_label:
        raise RuntimeError(
            f"{release.name} labels the Host {units['host'].service.label}, not as host.json does"
        )
    installed = _find_installed(host, effects)
    require_free_labels(units.values(), installed, effects.supervisor)
    return _Made(SettingsRead(path, before, config.local_port), config, made, installed)


def _start_units_and_bridges(
    host: RootHost,
    read: _Made,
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
    t_host = effects.monotonic()
    _start_host(host, units["host"], commit, timeout_s=req.health_timeout_s, effects=effects)
    read.settings.require_used_by(_answering(host, core, effects))
    wall_host_ready = effects.clock()
    timings["start_host_s"] = elapsed_seconds(t_host, effects.monotonic())
    beside.expect("host", partial(_host_services_down, host, core, effects))
    started.append(core.label)
    t_beside = effects.monotonic()
    for kind in _start_order(units)[1:]:
        unit = units[kind]
        with beside.step(kind):
            _start_unit(unit, effects)
            started.append(unit.service.label)
            beside.expect(
                kind,
                partial(_web_down, unit.service, config.deploy.web_port, release, effects)
                if kind == "web"
                else partial(_not_running, kind, unit.service, effects),
            )
    found = discover_bridges(host.agents_dir) if req.include_bridges else DiscoveredBridges()
    if found.units:
        t_bridges = effects.monotonic()
        for bridge in found.units:
            with beside.step(bridge.label):
                ref = ServiceRef(bridge.label, effects.uid)
                effects.supervisor.start(ref, unit_path=bridge.plist_path)
                started.append(bridge.label)
                beside.expect(bridge.label, partial(_not_running, bridge.label, ref, effects))
        timings["bridges_s"] = elapsed_seconds(t_bridges, effects.monotonic())
    waited = beside.settle(req.web_health_timeout_s)
    t_services_ready = effects.monotonic()
    wall_services_ready = effects.clock()
    timings["start_beside_s"] = elapsed_seconds(t_beside, t_services_ready)
    serving = require_release(_host_health(host, core, effects), commit)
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
        release = _current_release(layout)
        commit = _release_commit(release)
        read = _made_by(release, host, effects)
        _require_nothing_at_odds(
            host, read.config, read.units, read.installed, release=release, effects=effects
        )
        harness = _harness_release(read.config, commit)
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


def _harness_release(config: RootConfig, commit_sha: str) -> Path | None:
    """The Meiva Harness of a release, which is the one its Host runs."""
    if config.meiva_harness_executable is None:
        return None
    candidate = harness_root(config.meiva_home) / "releases" / commit_sha
    return candidate if candidate.is_dir() else None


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
            beside.expect(unit.label, partial(_not_running, unit.label, ref, effects))
    return tuple(restarted)


def _build_activate_spec(
    made: _Made,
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
        web_port=config.deploy.web_port,
        units=made.units,
        installed=made.installed,
        settings=made.settings,
        harness_release=_harness_release(config, commit_sha),
        launch_agents_dir=str(config.agents_dir),
        drain_timeout_s=req.drain_timeout_s,
        health_timeout_s=req.health_timeout_s,
        web_health_timeout_s=req.web_health_timeout_s,
        keep_releases=config.deploy.keep_releases,
        force=req.force,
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
        made = _made_by(layout.releases_dir / release_id, host, effects)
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
            with beside.step("removing old bridge releases"):
                _prune_old_bridge_releases(
                    config,
                    current_release=_link_name(layout.current_link),
                    previous_release=_link_name(layout.previous_link),
                )
            degraded = (*degraded, *beside.settle(req.web_health_timeout_s))
            core = ServiceRef(config.deploy.host_label, effects.uid)
            _ = require_updated(_host_health(host, core, effects), commit_sha)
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
        _maybe_remove_staging(layout, release_id)
    except Exception as exc:
        return RootActivateReply(
            node=host.node,
            ok=False,
            release_id=release_id,
            current_release=_link_name(layout.current_link),
            previous_release=_link_name(layout.previous_link),
            restarted_services=restarted_services,
            restarted_bridges=restarted_bridges,
            error=str(exc),
        )
    return RootActivateReply(
        node=host.node,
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
