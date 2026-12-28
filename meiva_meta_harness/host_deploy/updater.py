"""Host release activation and deployment-mode selection for the installed release services."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Literal, overload

from pydantic import ValidationError

from base.api_contracts.host.health import HostHealth
from base.host.boundary.json_values import is_object_dict
from base.host.env.processes import ProcessHomes
from base.native_process.os_platform import file_lock
from meiva_meta_harness.host.net.peer_exchange import (
    HOST_QUIESCE_PATH,
    HostQuiesceReply,
    HostQuiesceRequest,
    PeerErrorReply,
)
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessSupervisor,
    ServiceRef,
    ServiceState,
)
from meiva_meta_harness.host.system.systemd_supervisor import SystemdSupervisor

from .beside_core import BesideCore
from .config import LocalDeployConfig
from .contracts import (
    Clock,
    DeploymentMode,
    DeployResult,
    HealthProbe,
    HostLayout,
    LastStopRecord,
    Monotonic,
    Sleep,
    SubprocessRunner,
    UrlProbe,
)
from .fs_ops import (
    atomic_symlink,
    build_cross_step_downtime,
    clear_last_stop,
    default_health_probe,
    default_probe_url,
    default_run_subprocess,
    elapsed_seconds,
    read_deploy_status,
    read_last_stop,
    read_stage_timings,
    read_symlink_target,
    write_deploy_status,
)
from .host_check import AnsweringHost, SettingsRead, answering_host, require_updated
from .host_units import HostUnits, remove_replaced
from .internal.installed import InstalledServices, uses_permissions_launcher
from .launchd import (
    LaunchdSupervisor,
    web_serves_release,
)
from .meiva_entry import point_path_entry
from .node_deploy import (
    ConvergeHelper,
    HttpPost,
    converge_permissions_helper,
    default_http_post,
    read_local_token,
)
from .release_build import ImmutableOciRelease

_log = logging.getLogger(__name__)


@overload
def select_deployment(
    platform: str,
    *,
    mode: Literal[DeploymentMode.PROCESS] = DeploymentMode.PROCESS,
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
) -> ProcessSupervisor: ...


@overload
def select_deployment(
    platform: str,
    *,
    mode: Literal[DeploymentMode.OCI],
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
) -> ImmutableOciRelease: ...


def select_deployment(
    platform: str,
    *,
    mode: DeploymentMode | str = DeploymentMode.PROCESS,
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
) -> ProcessSupervisor | ImmutableOciRelease:
    """Select the host deployment implementation from explicit platform and mode inputs.

    `darwin` selects `LaunchdSupervisor`; `linux` selects the reserved `SystemdSupervisor` stub;
    `DeploymentMode.OCI` selects the reserved immutable OCI release-mode stub, which raises
    `NotImplementedError` on either platform. Selecting a stub never falls back to launchd.
    """
    if platform not in ("darwin", "linux"):
        raise ValueError(f"unsupported host platform {platform!r}: expected 'darwin' or 'linux'")
    resolved_mode = DeploymentMode(mode)
    if resolved_mode is DeploymentMode.OCI:
        return ImmutableOciRelease()
    if platform == "darwin":
        return LaunchdSupervisor(
            run_subprocess=run_subprocess,
            sleep=sleep,
            monotonic=monotonic,
        )
    return SystemdSupervisor()


@dataclass(frozen=True, slots=True)
class ActivateSpec:
    """One unified release activation for the installed release services."""

    release_id: str
    commit_sha: str
    host_home: str
    user_home: str
    uid: int
    deploy: LocalDeployConfig
    units: HostUnits
    # The services installed before.
    installed: InstalledServices
    # What `units` are made from.
    settings: SettingsRead
    # The Meiva Harness of this release, `<harness root>/releases/<commit>`, when the host has one.
    harness_release: Path | None = None
    launch_agents_dir: str | None = None
    drain_timeout_s: float = 120.0
    health_timeout_s: float = 30.0
    web_health_timeout_s: float = 30.0
    force: bool = False


class HostState(StrEnum):
    """How far an activation got with the Host."""

    UNTOUCHED = "untouched"
    ASKED_TO_STOP = "asked to stop"
    STOPPED = "stopped"
    STARTED = "started"


class _Activation:
    """One activation attempt; the instance holds the injected effects shared by every step."""

    def __init__(
        self,
        spec: ActivateSpec,
        *,
        clock: Clock,
        monotonic: Monotonic,
        sleep: Sleep,
        run_subprocess: SubprocessRunner,
        supervisor: ProcessSupervisor,
        probe_health: HealthProbe,
        probe_url: UrlProbe,
        http_post: HttpPost,
        converge_helper: ConvergeHelper,
        status_path: Path,
        activate_started_monotonic: float,
        activate_started_at: datetime,
        last_stop: LastStopRecord | None,
    ) -> None:
        self.spec = spec
        self.layout = HostLayout(Path(spec.host_home).resolve())
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep
        self.run, self.probe_health, self.probe_url = run_subprocess, probe_health, probe_url
        self.supervisor = supervisor
        self.http_post = http_post
        self.converge_helper = converge_helper
        self.status_path = status_path
        self.host_state = HostState.UNTOUCHED
        # The kinds of the services restarted so far; a failed update reports them as plain data.
        self.restarted: list[str] = []
        self.beside = BesideCore(monotonic, sleep)
        self.units = spec.units.specs(self.agents_dir(), uid=spec.uid)
        self.host = self.units["host"]
        self.t_act_start = activate_started_monotonic
        self.wall_act_start = activate_started_at
        self.last_stop = last_stop
        self.timings: dict[str, float] = {}
        self.quiesce_info: dict[str, object] | None = None
        self.was_stopped_before_activate = False
        self.t_quiesce_start: float | None = None
        self.t_stop_start: float | None = None
        self.t_host_ready: float | None = None
        self.t_services_ready: float | None = None
        self.wall_host_ready: datetime | None = None
        self.wall_services_ready: datetime | None = None

    def agents_dir(self) -> Path:
        spec = self.spec
        if spec.launch_agents_dir:
            return Path(spec.launch_agents_dir)
        return Path(spec.user_home) / "Library" / "LaunchAgents"

    def answering(self, service: ServiceRef) -> AnsweringHost | None:
        return answering_host(
            self.supervisor.status(service).pid,
            home=self.layout.host_home,
            run_subprocess=self.run,
            probe=self.probe_health,
        )

    def quiesce(self, service: ServiceRef) -> HostQuiesceReply:
        """Ask a running Host to stop admitting turns before it is stopped."""
        spec = self.spec
        host = self.answering(service)
        if host is None:
            raise RuntimeError(
                f"{service.label} runs but does not answer, so it cannot be asked to end its turns; "
                "a forced update does not ask"
            )
        token = read_local_token(self.layout.config_path)
        url = f"http://127.0.0.1:{host.port}{HOST_QUIESCE_PATH}"
        request = HostQuiesceRequest(timeout_s=spec.drain_timeout_s)
        status, body = self.http_post(
            url,
            request.model_dump(mode="json", exclude_defaults=True),
            token,
            spec.drain_timeout_s + 5.0,
        )
        if status != 200:
            try:
                error = PeerErrorReply.model_validate(body)
            except ValidationError as exc:
                raise RuntimeError(f"host quiesce rejected (HTTP {status})") from exc
            raise RuntimeError(f"host quiesce rejected (HTTP {status}): {error.error}")
        try:
            reply = HostQuiesceReply.model_validate(body)
        except ValidationError as exc:
            raise RuntimeError("host quiesce reply does not match its contract") from exc
        if not reply.ok or not reply.quiescing:
            raise RuntimeError("host did not enter quiesce")
        return reply

    def host_health(self) -> HostHealth | None:
        host = self.answering(self.host.service)
        return None if host is None else host.health

    def wait_host_healthy(self) -> None:
        deadline = self.monotonic() + self.spec.health_timeout_s
        while (health := self.host_health()) is None or health.sha != self.spec.commit_sha:
            if self.monotonic() >= deadline:
                raise RuntimeError("host health probe failed")
            self.sleep(0.25)

    def host_services_down(self) -> tuple[str, ...]:
        health = self.host_health()
        return ("host: it does not answer",) if health is None else health.services_down()

    def web_healthy(self, label: str, release: Path) -> bool:
        return web_serves_release(
            ServiceRef(label, self.spec.uid),
            supervisor=self.supervisor,
            port=self.spec.deploy.web_port,
            release=release,
            run_subprocess=self.run,
            probe_url=self.probe_url,
        )

    def _down(self, kind: str, label: str, release: Path) -> tuple[str, ...]:
        """What is wrong with one restarted service beside the Host."""
        if kind == "web":
            served = self.web_healthy(label, release)
            why = f"web: it does not serve /login from {release.name} with HTTP 200"
        else:
            served = self.supervisor.status(ServiceRef(label, self.spec.uid)).pid is not None
            why = f"{kind}: it is not running after its restart"
        return () if served else (why,)

    def start_units(self, release: Path) -> tuple[str, ...]:
        """Start the Host, then restart everything beside it. Raises when the Host's core does not
        serve; returns what else does not work."""
        wrapped = uses_permissions_launcher(self.host.content)
        if wrapped:
            self.converge_permissions_helper(release)
        t_start_host = self.monotonic()
        self.spec.units.install_launchers(self.layout)
        _ = self.supervisor.reload(self.host)
        self.restarted.append("host")
        self.host_state = HostState.STARTED
        self.wait_host_healthy()
        self.t_host_ready = self.monotonic()
        self.wall_host_ready = self.clock()
        self.timings["start_host_s"] = elapsed_seconds(t_start_host, self.t_host_ready)
        self.spec.settings.require_used_by(self.answering(self.host.service))
        self.beside.expect("host", self.host_services_down)
        t_beside = self.monotonic()
        if not wrapped:
            with self.beside.step("permissions-helper"):
                self.converge_permissions_helper(release)
        for kind, unit in self.units.items():
            if kind == "host":
                continue
            with self.beside.step(kind):
                _ = self.supervisor.reload(unit)
                self.restarted.append(kind)
                self.beside.expect(kind, partial(self._down, kind, unit.service.label, release))
        degraded = self.beside.settle(self.spec.web_health_timeout_s)
        self.t_services_ready = self.monotonic()
        self.wall_services_ready = self.clock()
        self.timings["start_beside_s"] = elapsed_seconds(t_beside, self.t_services_ready)
        health = require_updated(self.host_health(), self.spec.commit_sha)
        return (*self.spec.units.problem_lines(), *degraded, *health.agents_left_out())

    def converge_permissions_helper(self, release: Path) -> None:
        user = Path(self.spec.user_home)
        deploy = self.spec.deploy
        result = self.converge_helper(
            release,
            homes=ProcessHomes(
                user, self.layout.host_home, deploy.meiva_home_for(user_home=user).resolve()
            ),
            agents_dir=self.agents_dir(),
            supervisor=self.supervisor,
            path_env=deploy.extra_path,
            network=deploy.env,
            run_subprocess=self.run,
        )
        if isinstance(result, str):
            failure = RuntimeError(result)
            raise failure

    def _quiesce_running(self, running: list[ServiceRef]) -> None:
        t_quiesce = self.monotonic()
        self.t_quiesce_start = t_quiesce
        self.quiesce_info = {"forced": False, "drained": None, "remaining_turns": None}
        replies: list[HostQuiesceReply] = []
        try:
            for service in running:
                self.host_state = HostState.ASKED_TO_STOP
                replies.append(self.quiesce(service))
        finally:
            self.timings["quiesce_s"] = elapsed_seconds(t_quiesce, self.monotonic())
        self.quiesce_info = {
            "forced": False,
            "drained": all(reply.drained for reply in replies),
            "remaining_turns": sum(reply.running_turns for reply in replies),
        }

    # meiva:note
    # `current` moves only while no Host runs. Wherever an update is interrupted, a running Host is
    # therefore the one that `current` names, and without one `meiva start` runs what it names.
    def stop_hosts(self) -> None:
        """End the turns unless forced, then stop every installed Host and know that it is gone."""
        hosts = [one.service for one in self.spec.installed.hosts()]
        states = {one: self.supervisor.status(one).state for one in hosts}
        running = [one for one, state in states.items() if state is ServiceState.RUNNING]
        unknown = [one.label for one, state in states.items() if state is ServiceState.UNKNOWN]
        if unknown and not self.spec.force:
            raise RuntimeError(
                f"whether {', '.join(unknown)} runs is unknown, so its turns could be cut off; "
                "a forced update stops it all the same"
            )
        self.was_stopped_before_activate = not running
        if self.spec.force:
            self.quiesce_info = {"forced": True, "drained": None, "remaining_turns": None}
        elif running:
            self._quiesce_running(running)
        # The turns may have taken long to end.
        self.spec.settings.require_unedited()
        t_stop = self.monotonic()
        self.t_stop_start = t_stop
        if running:
            self.host_state = HostState.ASKED_TO_STOP
        for service in hosts:
            self.supervisor.stop(service)
        self.timings["stop_host_s"] = elapsed_seconds(t_stop, self.monotonic())
        self.host_state = HostState.STOPPED

    def build_downtime(self) -> dict[str, object]:
        """Build single-step and optional cross-step downtime metrics collected so far."""
        anchor = (
            self.t_act_start
            if self.was_stopped_before_activate or self.t_stop_start is None
            else self.t_stop_start
        )
        freeze_anchor = anchor if self.t_quiesce_start is None else self.t_quiesce_start
        downtime: dict[str, object] = {
            "was_stopped_before_activate": self.was_stopped_before_activate,
        }
        if self.t_host_ready is not None:
            downtime["host_downtime_s"] = elapsed_seconds(anchor, self.t_host_ready)
            downtime["turn_freeze_s"] = elapsed_seconds(freeze_anchor, self.t_host_ready)
        if self.t_services_ready is not None:
            downtime["service_downtime_s"] = elapsed_seconds(anchor, self.t_services_ready)
        if self.last_stop is not None:
            downtime.update(
                build_cross_step_downtime(
                    self.last_stop,
                    host_ready_at=self.wall_host_ready,
                    services_ready_at=self.wall_services_ready,
                    activate_started_at=self.wall_act_start,
                )
            )
        return downtime

    def metrics_extra(self) -> dict[str, object]:
        """Return metrics fields (`timings`, `downtime`, optional `quiesce`) for status JSON."""
        extra: dict[str, object] = {
            "timings": dict(self.timings),
            "downtime": self.build_downtime(),
        }
        if self.quiesce_info is not None:
            extra["quiesce"] = dict(self.quiesce_info)
        return extra

    def switch_release(self, release: Path) -> None:
        # The harness first: when its link cannot be replaced, `previous` still names the release to
        # go back to.
        harness = self.spec.harness_release
        if harness is not None:
            atomic_symlink(harness.parent.parent / "current", harness)
        prior = read_symlink_target(self.layout.current_link)
        if prior is not None and prior != release:
            atomic_symlink(self.layout.previous_link, prior)
        atomic_symlink(self.layout.current_link, release)

    def where_it_stopped(self) -> str:
        """What the user finds after a failure, and how to go on."""
        current = read_symlink_target(self.layout.current_link)
        active = f"{'no release' if current is None else current.name} is active"
        if self.host_state is HostState.ASKED_TO_STOP:
            return f"{active} and its Host was asked to stop; run `meiva stop`, then `meiva start`"
        if self.host_state is HostState.STOPPED:
            return f"{active} and the Host is stopped; `meiva start` starts it"
        return active

    def run_activation(self) -> tuple[DeployResult, dict[str, object]]:
        """Stop the Host, switch, start and check. A Host whose core does not serve raises and is
        left where it stopped; whatever else does not work is in the result."""
        spec, layout = self.spec, self.layout
        release_dir = layout.releases_dir / spec.release_id
        if not release_dir.is_dir():
            raise FileNotFoundError(f"Staged release not found: {release_dir}")
        self.stop_hosts()
        t_switch = self.monotonic()
        self.switch_release(release_dir)
        with self.beside.step("the meiva command"):
            _ = point_path_entry(Path(spec.user_home), layout.current_link)
        removed = remove_replaced(
            spec.installed, spec.units, supervisor=self.supervisor, beside=self.beside
        )
        self.timings["switch_release_s"] = elapsed_seconds(t_switch, self.monotonic())
        degraded = self.start_units(release_dir)
        message = f"Activated release {spec.release_id}"
        if degraded:
            message += "; degraded: " + "; ".join(degraded)
        extra: dict[str, object] = {
            "removed_services": removed,
            "restarted_services": list(self.restarted),
        }
        return self.result("active", message, degraded), extra

    def result(self, status: str, message: str, degraded: tuple[str, ...] = ()) -> DeployResult:
        cur, prev = (
            read_symlink_target(self.layout.current_link),
            read_symlink_target(self.layout.previous_link),
        )
        return DeployResult(
            release_id=self.spec.release_id,
            status=status,
            current_target=str(cur) if cur else None,
            previous_target=str(prev) if prev else None,
            message=message,
            degraded=degraded,
        )


def _base_status_extra(status_path: Path, commit_sha: str) -> dict[str, object]:
    base_extra: dict[str, object] = {"commit_sha": commit_sha}
    prior_stage_timings = read_stage_timings(status_path)
    if prior_stage_timings is not None:
        base_extra["stage_timings"] = prior_stage_timings
    prior_doc = read_deploy_status(status_path)
    prior_staged_at = prior_doc.get("staged_at") if prior_doc is not None else None
    if isinstance(prior_staged_at, str):
        base_extra["staged_at"] = prior_staged_at
    prior_prune = prior_doc.get("prune") if prior_doc is not None else None
    if is_object_dict(prior_prune):
        base_extra["prune"] = prior_prune
    return base_extra


def _log_activation_metrics(
    release_id: str, status: str, status_path: Path, fallback: dict[str, object]
) -> None:
    doc = read_deploy_status(status_path)
    summary = {
        "timings": doc.get("timings") if doc is not None else fallback.get("timings"),
        "downtime": doc.get("downtime") if doc is not None else fallback.get("downtime"),
    }
    quiesce = doc.get("quiesce") if doc is not None else fallback.get("quiesce")
    if quiesce is not None:
        summary["quiesce"] = quiesce
    _log.info(
        "activate_release complete release_id=%s status=%s metrics=%s",
        release_id,
        status,
        json.dumps(summary, sort_keys=True),
    )


def run_transient_update(
    spec: ActivateSpec,
    *,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    supervisor: ProcessSupervisor,
    run_subprocess: SubprocessRunner = default_run_subprocess,
    probe_health: HealthProbe = default_health_probe,
    probe_url: UrlProbe = default_probe_url,
    http_post: HttpPost = default_http_post,
    converge_helper: ConvergeHelper = converge_permissions_helper,
) -> DeployResult:
    layout = HostLayout(Path(spec.host_home).resolve())
    status_path = layout.deploy_runs_dir / f"{spec.release_id}.json"
    with file_lock(layout.activation_lock):
        t_act_start = monotonic()
        wall_act_start = clock()
        last_stop = read_last_stop(layout)
        cur, prev = (
            read_symlink_target(layout.current_link),
            read_symlink_target(layout.previous_link),
        )
        base_extra = _base_status_extra(status_path, spec.commit_sha)
        write_deploy_status(
            status_path,
            DeployResult(
                release_id=spec.release_id,
                status="activating",
                current_target=str(cur) if cur else None,
                previous_target=str(prev) if prev else None,
                message=f"Activating release {spec.release_id}",
            ),
            now=wall_act_start,
            extra=base_extra,
        )
        activation = _Activation(
            spec,
            clock=clock,
            monotonic=monotonic,
            sleep=sleep,
            run_subprocess=run_subprocess,
            supervisor=supervisor,
            probe_health=probe_health,
            probe_url=probe_url,
            http_post=http_post,
            converge_helper=converge_helper,
            status_path=status_path,
            activate_started_monotonic=t_act_start,
            activate_started_at=wall_act_start,
            last_stop=last_stop,
        )
        try:
            result, extra = activation.run_activation()
        except Exception as exc:
            _log.warning("Update to %s failed and stays where it stopped: %s", spec.release_id, exc)
            result = activation.result("failed", f"{exc}. {activation.where_it_stopped()}")
            extra = {
                "restarted_services": list(activation.restarted),
                # Of the services restarted, only the Host's core can make an update fail.
                "failed_service": "host" if activation.restarted else None,
                "host_state": activation.host_state,
            }
        activation.timings["total_s"] = elapsed_seconds(t_act_start, monotonic())
        metrics = activation.metrics_extra()
        ok = result.status == "active"
        write_deploy_status(
            status_path,
            result,
            now=clock(),
            extra={**base_extra, **extra, **metrics, "ok": ok, "prune_pending": False},
        )
        if ok:
            clear_last_stop(layout)
        _log_activation_metrics(spec.release_id, result.status, status_path, metrics)
        return result
