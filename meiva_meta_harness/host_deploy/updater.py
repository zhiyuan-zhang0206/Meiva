"""Host release activation and deployment-mode selection for the installed release services."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from functools import partial
from importlib.resources import files
from pathlib import Path
from typing import Literal, overload

from pydantic import ValidationError

from base.api_contracts.host.health import HostHealth
from base.native_process.os_platform import file_lock
from meiva.support.credentials import NO_CREDENTIALS, read_credentials_file
from meiva_meta_harness.host.net.peer_exchange import (
    HOST_QUIESCE_PATH,
    HostQuiesceReply,
    HostQuiesceRequest,
    PeerErrorReply,
)
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessSupervisor,
    ServiceRef,
    UnitSpec,
)
from meiva_meta_harness.host.system.systemd_supervisor import SystemdSupervisor

from .beside_core import BesideCore
from .contracts import (
    ActivateSpec,
    Clock,
    DeploymentMode,
    DeployResult,
    HealthProbe,
    HostLayout,
    Monotonic,
    Sleep,
    SubprocessRunner,
    UrlProbe,
)
from .deploy_prune import PruneFn, prune_superseded, run_post_active_prune
from .fs_ops import (
    atomic_symlink,
    default_health_probe,
    default_probe_url,
    default_run_subprocess,
    read_symlink_target,
    write_bytes_atomic,
    write_deploy_status,
)
from .launchd import (
    LaunchdSupervisor,
    web_serves_release,
)
from .meiva_entry import point_path_entry
from .node_deploy import (
    HttpPost,
    default_http_post,
    read_local_token,
)
from .plist import (
    SIDECAR_MODULES,
    UnitSpecContext,
    installed_sidecar_kinds,
    make_unit_context,
    render_unit_spec,
    selected_unit_kinds,
    sidecar_plist_label,
)
from .release_build import ImmutableOciRelease

_log = logging.getLogger(__name__)

_RELOAD_EXIT_TIMEOUT_S = 60.0

# The stdlib-only launchers every unit plist runs; a release ships them, activation installs them.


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


def _contains_module(release: Path, module: str) -> bool:
    source = Path(*module.split(".")).with_suffix(".py")
    return any(
        (site / source).is_file() for site in release.glob(".venv/lib/python*/site-packages")
    )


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
        status_path: Path,
    ) -> None:
        self.spec = spec
        self.layout = HostLayout(Path(spec.host_home).resolve())
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep
        self.run, self.probe_health, self.probe_url = run_subprocess, probe_health, probe_url
        self.supervisor = supervisor
        self.http_post = http_post
        self.status_path = status_path
        # True while the host was asked to stop admitting turns and was not reloaded yet.
        self.quiesced = False
        # The kinds of the services restarted so far; a failed update reports them as plain data.
        self.restarted: list[str] = []
        self.beside = BesideCore(monotonic, sleep)

    def agents_dir(self) -> Path:
        spec = self.spec
        if spec.launch_agents_dir:
            return Path(spec.launch_agents_dir)
        return Path(spec.user_home) / "Library" / "LaunchAgents"

    def _replace(self, path: Path, data: bytes, *, mode: int) -> None:
        if path.is_file() and path.read_bytes() == data:
            return
        write_bytes_atomic(path, data, mode=mode)

    def _unit_context(self) -> UnitSpecContext:
        spec = self.spec
        deploy = spec.deploy
        if deploy is None:
            raise ValueError("activation spec has no typed deploy configuration")
        home = Path(spec.host_home).resolve()
        config_path = Path(spec.config_path).resolve()
        user_home = Path(spec.user_home).resolve()
        node = spec.node_name.strip()
        if not node:
            raise ValueError("activation spec has no node name")
        credentials = NO_CREDENTIALS
        credentials_file: Path | None = None
        if spec.credentials_file is not None:
            credentials_file = Path(spec.credentials_file).resolve()
            credentials = read_credentials_file(credentials_file, uid=spec.uid)
        return make_unit_context(
            host_home=home,
            user_home=user_home,
            config_path=config_path,
            node=node,
            deploy=deploy,
            agents_dir=self.agents_dir(),
            credentials_file=credentials_file,
            credentials=credentials,
            memory_search_uri=spec.memory_search_uri,
        )

    def _rendered_units(self, release: Path) -> dict[str, UnitSpec]:
        """The units this host runs on `release`, by kind.

        A sidecar that `release` does not contain is left out: going back to an older release
        would otherwise leave launchd restarting a module that is not there.
        """
        context = self._unit_context()
        return {
            kind: render_unit_spec(kind, context, uid=self.spec.uid)
            for kind in selected_unit_kinds(context)
            if kind not in SIDECAR_MODULES or _contains_module(release, SIDECAR_MODULES[kind])
        }

    def remove_other_sidecars(self, units: Mapping[str, UnitSpec]) -> list[str]:
        """Stop and remove every sidecar of this host that is installed and not in `units`."""
        removed: list[str] = []
        for kind in installed_sidecar_kinds(self.agents_dir(), self.spec.node_name):
            if kind in units:
                continue
            label = sidecar_plist_label(self.spec.node_name, kind)
            service = ServiceRef(label, self.spec.uid)
            with self.beside.step(f"removing {kind}"):
                self.supervisor.stop(service, timeout_s=_RELOAD_EXIT_TIMEOUT_S)
                self.supervisor.remove(service, unit_path=self.agents_dir() / f"{label}.plist")
                removed.append(kind)
        return removed

    def install_entrypoints(self) -> None:
        resources = files("meiva_meta_harness.entrypoints")
        for name in ("node_entry.py", "web_entry.py"):
            self._replace(
                self.layout.bin_dir / name, resources.joinpath(name).read_bytes(), mode=0o755
            )

    def quiesce(self) -> None:
        """Ask the local host to stop admitting turns before activation."""
        spec = self.spec
        token = read_local_token(Path(spec.config_path))
        url = f"http://127.0.0.1:{spec.port}{HOST_QUIESCE_PATH}"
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

    def host_health(self) -> HostHealth | None:
        """One probe of the Host's control port; None unless it serves the new commit."""
        health = self.probe_health(f"http://127.0.0.1:{self.spec.port}/healthz", 2.0)
        return health if health is not None and health.sha == self.spec.commit_sha else None

    def wait_host_healthy(self) -> None:
        deadline = self.monotonic() + self.spec.health_timeout_s
        while self.host_health() is None:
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
            port=self.spec.web_port,
            release=release,
            run_subprocess=self.run,
            probe_url=self.probe_url,
        )

    def restart(self, label: str) -> None:
        _ = self.supervisor.reload(
            ServiceRef(label, self.spec.uid),
            unit_path=self.agents_dir() / f"{label}.plist",
            timeout_s=_RELOAD_EXIT_TIMEOUT_S,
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

    def start_units(self, units: Mapping[str, UnitSpec], release: Path) -> tuple[str, ...]:
        """Install and restart the Host, then everything beside it. Raises when the Host's core does
        not serve; returns what else does not work."""
        self.install_entrypoints()
        host = units["host"]
        self.supervisor.install(host)
        self.restarted.append("host")
        self.restart(host.service.label)
        self.quiesced = False
        self.wait_host_healthy()
        self.beside.expect("host", self.host_services_down)
        for kind, unit in units.items():
            if kind == "host":
                continue
            label = unit.service.label
            with self.beside.step(kind):
                self.supervisor.install(unit)
                self.restart(label)
                self.restarted.append(kind)
                self.beside.expect(kind, partial(self._down, kind, label, release))
        degraded = self.beside.settle(self.spec.web_health_timeout_s)
        health = self.host_health()
        if health is None:
            raise RuntimeError("the Host stopped serving after it had started")
        if health.no_agent_database_opens:
            raise RuntimeError(
                "this release opens the database of no Agent here: "
                + "; ".join(health.agents_left_out())
            )
        return (*degraded, *health.agents_left_out())

    def stop_admitting(self) -> None:
        """Quiesce the host unless forced."""
        if not self.spec.force:
            self.quiesce()
            self.quiesced = True

    def point_cli_entry(self) -> None:
        try:
            _ = point_path_entry(Path(self.spec.user_home), self.layout.current_link)
        except OSError:
            _log.warning("Could not point the PATH meiva entry at current", exc_info=True)

    def run_activation(self) -> tuple[DeployResult, dict[str, object]]:
        """Flip, restart and check. A Host whose core does not serve raises and is left where it
        stopped; whatever else does not work is in the result."""
        spec, layout = self.spec, self.layout
        release_dir = layout.releases_dir / spec.release_id
        if not release_dir.is_dir():
            raise FileNotFoundError(f"Staged release not found: {release_dir}")
        prior = read_symlink_target(layout.current_link)
        units = self._rendered_units(release_dir)
        self.stop_admitting()
        if prior is not None and prior != release_dir:
            atomic_symlink(layout.previous_link, prior)
        atomic_symlink(layout.current_link, release_dir)
        self.point_cli_entry()
        removed = self.remove_other_sidecars(units)
        degraded = self.start_units(units, release_dir)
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
    prune: PruneFn = prune_superseded,
) -> DeployResult:
    layout = HostLayout(Path(spec.host_home).resolve())
    status_path = layout.deploy_runs_dir / f"{spec.release_id}.json"
    with file_lock(layout.activation_lock):
        cur, prev = (
            read_symlink_target(layout.current_link),
            read_symlink_target(layout.previous_link),
        )
        base_extra: dict[str, object] = {"commit_sha": spec.commit_sha}
        write_deploy_status(
            status_path,
            DeployResult(
                release_id=spec.release_id,
                status="activating",
                current_target=str(cur) if cur else None,
                previous_target=str(prev) if prev else None,
                message=f"Activating release {spec.release_id}",
            ),
            now=clock(),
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
            status_path=status_path,
        )
        try:
            result, extra = activation.run_activation()
        except Exception as exc:
            _log.warning("Update to %s failed and stays where it stopped: %s", spec.release_id, exc)
            result = activation.result("failed", str(exc))
            extra = {
                "restarted_services": list(activation.restarted),
                # Of the services restarted, only the Host's core can make an update fail.
                "failed_service": "host" if activation.restarted else None,
                "quiesced": activation.quiesced,
            }
        ok = result.status == "active"
        write_deploy_status(
            status_path,
            result,
            now=clock(),
            extra={**base_extra, **extra, "ok": ok, "prune_pending": ok},
        )
        if ok:
            run_post_active_prune(
                spec.release_id,
                spec.keep_releases,
                activation.layout,
                status_path=status_path,
                prune=prune,
            )
        return result
