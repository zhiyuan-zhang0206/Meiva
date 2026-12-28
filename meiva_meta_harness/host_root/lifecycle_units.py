"""Injected effects, release preparation, and health/unit probes for `meiva-root` lifecycle."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from base.api_contracts.host.health import HostHealth
from base.api_contracts.host.root import RootServiceState
from base.host.boundary.json_values import is_object_list
from base.native_process.loaded_commit import read_release_record
from base.paths import harness_root
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessSupervisor,
    ServiceRef,
    ServiceState,
    UnitSpec,
)
from meiva_meta_harness.host_deploy import (
    ActivateSpec,
    Clock,
    ConvergeHelper,
    DeployResult,
    HealthProbe,
    HostLayout,
    HostUnits,
    HttpPost,
    InstalledService,
    InstalledServices,
    Monotonic,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    converge_permissions_helper,
    find_installed,
    parse_definition,
    process_release,
    read_deploy_status,
    read_symlink_target,
    require_free_labels,
    resolve_host_config_path,
    run_transient_update,
    service_arguments,
    web_serves_release,
)
from meiva_meta_harness.host_deploy.host_check import AnsweringHost, SettingsRead, answering_host

from .config import RootConfig, RootHost
from .staging import StageOutcome, StageSteps, render_release_units, stage_release

POLL_INTERVAL_S = 0.25
LAUNCH_TIMEOUT_S = 5.0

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
        converge_helper=effects.converge_helper,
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
    activate_host: ActivateHostFn = _default_activate_host
    stage_steps: StageSteps | None = None
    stage_fn: StageFn = stage_release
    render_units: RenderUnitsFn = render_release_units
    converge_helper: ConvergeHelper = converge_permissions_helper


@dataclass(frozen=True, slots=True)
class PreparedRelease:
    """What one operation goes by from its first step to its last."""

    settings: SettingsRead
    config: RootConfig
    units: HostUnits
    installed: InstalledServices


def service_state(name: str, service: ServiceRef, *, effects: RootEffects) -> RootServiceState:
    st = effects.supervisor.status(service)
    return RootServiceState(
        name=name,
        label=service.label,
        running=st.state is ServiceState.RUNNING,
        pid=st.pid,
    )


def link_name(link: Path) -> str | None:
    target = read_symlink_target(link)
    return None if target is None else target.name


def find_installed_services(host: RootHost, effects: RootEffects) -> InstalledServices:
    return find_installed(host.agents_dir, host.host_home, uid=effects.uid)


def answering(host: RootHost, service: ServiceRef, effects: RootEffects) -> AnsweringHost | None:
    return answering_host(
        effects.supervisor.status(service).pid,
        home=host.host_home,
        run_subprocess=effects.run_subprocess,
        probe=effects.probe_health,
    )


def host_health(host: RootHost, service: ServiceRef, effects: RootEffects) -> HostHealth | None:
    found = answering(host, service, effects)
    return None if found is None else found.health


def host_services_down(
    host: RootHost, service: ServiceRef, effects: RootEffects
) -> tuple[str, ...]:
    health = host_health(host, service, effects)
    return ("host: it does not answer",) if health is None else health.services_down()


def not_running(name: str, ref: ServiceRef, effects: RootEffects) -> tuple[str, ...]:
    running = effects.supervisor.status(ref).state is ServiceState.RUNNING
    return () if running else (f"{name}: it is not running",)


def web_healthy(service: ServiceRef, port: int, release: Path, effects: RootEffects) -> bool:
    return web_serves_release(
        service,
        supervisor=effects.supervisor,
        port=port,
        release=release,
        run_subprocess=effects.run_subprocess,
        probe_url=effects.probe_url,
    )


def web_down(
    service: ServiceRef, port: int, release: Path, effects: RootEffects
) -> tuple[str, ...]:
    if web_healthy(service, port, release, effects):
        return ()
    return (f"web: it does not serve /login from {release.name} on port {port}",)


def wait_until(predicate: Callable[[], bool], *, timeout_s: float, effects: RootEffects) -> bool:
    deadline = effects.monotonic() + max(0.0, timeout_s)
    while not predicate():
        if effects.monotonic() >= deadline:
            return False
        effects.sleep(POLL_INTERVAL_S)
    return True


def installed_web_port(web: InstalledService) -> int:
    arguments = service_arguments(web.definition)
    return int(arguments[arguments.index("--port") + 1])


def release_commit(release: Path) -> str:
    record = read_release_record(release)
    if record is None:
        raise RuntimeError(f"{release.name} does not say of which commit it is")
    return record.commit


def runs_another_release(
    one: InstalledService, release: Path, effects: RootEffects
) -> tuple[str, ...]:
    pid = effects.supervisor.status(one.service).pid
    runs = None if pid is None else process_release(pid, release.parent, effects.run_subprocess)
    if runs in {None, release.name}:
        return ()
    return (f"{one.kind}: it runs {runs}, not {release.name}",)


def current_release(layout: HostLayout) -> Path:
    release = read_symlink_target(layout.current_link)
    if release is None:
        raise RuntimeError("no release is active on this host; run `meiva update`")
    return release


def harness_release(config: RootConfig, commit_sha: str) -> Path | None:
    """The Meiva Harness of a release, which is the one its Host runs; None for a Host without one.

    Raises when it is not installed: the Host would go on with the harness of another release.
    """
    if config.meiva_harness_executable is None:
        return None
    candidate = harness_root(config.meiva_home) / "releases" / commit_sha
    if not candidate.is_dir():
        raise FileNotFoundError(
            f"the Meiva Harness of commit {commit_sha} is not installed at {candidate}; update to a "
            "release staged since host.json has meiva_harness_executable, or remove that setting"
        )
    return candidate


def running_release(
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

    _ = wait_until(known, timeout_s=LAUNCH_TIMEOUT_S, effects=effects)
    return pid is not None, release


def at_odds(
    host: RootHost,
    one: InstalledService,
    unit: UnitSpec | None,
    *,
    port: int,
    release: Path,
    effects: RootEffects,
) -> str | None:
    """Why a running service is not what this start would make it; None when it is, or is down."""
    running, runs = running_release(one.service, release.parent, effects)
    if not running:
        return None
    found = answering(host, one.service, effects) if one.kind == "host" else None
    if (
        unit is None
        or unit.service != one.service
        or parse_definition(unit.content) != one.definition
        or (found is not None and found.port != port)
    ):
        return "it runs with other settings than host.json has now"
    if runs != release.name:
        return f"it runs {runs or 'an unknown release'}, not {release.name}"
    if found is not None and found.health.quiescing:
        return "it starts no new turns, because it was asked to stop"
    return None


# meiva:note
# A start never touches a service that runs, so it cannot give it other settings or another release.
# Going on beside it would leave a host that is partly the one and partly the other, and calling that
# a success would hide a stop or an update that was interrupted.
def require_nothing_at_odds(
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
        why = at_odds(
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


def prepare_release(release: Path, host: RootHost, effects: RootEffects) -> PreparedRelease:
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
    installed = find_installed_services(host, effects)
    require_free_labels(units.values(), installed, effects.supervisor)
    return PreparedRelease(SettingsRead(path, before, config.local_port), config, made, installed)


__all__ = [
    "ActivateHostFn",
    "PreparedRelease",
    "RenderUnitsFn",
    "RootEffects",
    "StageFn",
    "answering",
    "at_odds",
    "current_release",
    "find_installed_services",
    "harness_release",
    "host_health",
    "host_services_down",
    "installed_web_port",
    "link_name",
    "not_running",
    "prepare_release",
    "release_commit",
    "require_nothing_at_odds",
    "running_release",
    "runs_another_release",
    "service_state",
    "wait_until",
    "web_down",
    "web_healthy",
]
