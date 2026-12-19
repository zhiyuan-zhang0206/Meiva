"""Transient host updater and deployment-mode selection for the installed release services."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, overload

from pydantic import TypeAdapter, ValidationError

from base.host.net.peer_exchange import (
    HostQuiesceReply,
    HostQuiesceRequest,
)
from base.host.system.process_supervisor import ProcessSupervisor, ServiceRef, UnitSpec
from base.host.system.systemd_supervisor import SystemdSupervisor
from base.native_process.os_platform import Platform, file_lock
from base.paths.host_home import host_home

from .config import DEFAULT_EXTRA_PATH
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
from .deploy_timings import (
    EchoSink,
    StageRecorder,
    configure_deploy_logging,
)
from .fs_ops import (
    atomic_symlink,
    default_health_probe,
    default_probe_url,
    default_run_subprocess,
    read_symlink_target,
    write_bytes_atomic,
    write_deploy_status,
    write_text_atomic,
)
from .git_store import diff_release_paths
from .launchd import (
    LaunchdSupervisor,
    bridge_pid_matches,
    bridge_release_pid,
    web_serves_release,
)
from .meiva_entry import point_path_entry
from .node_deploy import (
    HttpPost,
    count_running_turns,
    default_http_post,
    host_plist_path,
    read_configured_credentials_file,
    read_configured_deploy,
    read_configured_node,
    read_local_token,
)
from .plist import (
    BRIDGE_PLIST_PREFIX,
    SIDECAR_MODULES,
    UnitSpecContext,
    discover_bridge_labels,
    discover_installed_services,
    render_unit_spec,
)
from .release_build import ImmutableOciRelease

_log = logging.getLogger(__name__)

DiffFn = Callable[..., tuple[str, ...] | None]

# Bounds the wait before the first bridge PID recheck; two 0.25s retry samples follow.
_BRIDGE_PID_RECHECK_S = 1.0
_RELOAD_EXIT_TIMEOUT_S = 60.0

# The stdlib-only launchers every unit plist runs; a release ships them, activation installs them.
_ENTRYPOINT_SOURCE = Path("scripts") / "host_ops" / "host_deploy"
_FALLBACK_PYTHON_BIN: Final[Path] = Path("/usr/bin/python3")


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


def _parse_ts(value: object) -> float | None:
    """Epoch seconds from an ISO-8601 string or a number; None when unparseable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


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
        recorder: StageRecorder,
        diff_paths: DiffFn,
        status_path: Path,
    ) -> None:
        self.spec = spec
        self.layout = HostLayout(Path(spec.host_home).resolve())
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep
        self.run, self.probe_health, self.probe_url = run_subprocess, probe_health, probe_url
        self.supervisor = supervisor
        self.http_post, self.recorder, self.diff_paths = http_post, recorder, diff_paths
        self.status_path = status_path
        self.quiesce_started_at: float | None = None
        # True while the host was asked to stop admitting turns and was not reloaded yet.
        self.quiesced = False
        # The host plist to reload the host from (bootout and bootstrap) instead of a signal restart.
        self.host_plist: Path | None = None
        # The kinds of the services restarted so far; a failed update reports them as plain data.
        self.restarted: list[str] = []

    def agents_dir(self) -> Path:
        spec = self.spec
        if spec.launch_agents_dir:
            return Path(spec.launch_agents_dir)
        return Path(spec.user_home) / "Library" / "LaunchAgents"

    def installed(self) -> dict[str, str]:
        spec = self.spec
        discovered = (
            discover_installed_services(
                self.agents_dir(),
                spec.node_name,
                host_label=spec.host_label,
                web_label=spec.web_label,
            )
            if spec.node_name
            else {}
        )
        web_label = spec.web_label if spec.web_label is not None else discovered.get("web")
        installed = {
            "host": spec.host_label,
            **({"web": web_label} if web_label is not None else {}),
            **{kind: discovered[kind] for kind in SIDECAR_MODULES if kind in discovered},
        }
        bridges = discover_bridge_labels(
            self.agents_dir(),
            self.layout.host_home,
            default_home=host_home(os.environ, user_home=Path(spec.user_home)),
        )
        installed.update((label, label) for label in bridges)
        return installed

    def derived_host_plist(self) -> bytes | None:
        """The host plist prepare derived with this release (`host preflight`), when there is one."""
        path = host_plist_path(self.layout, self.spec.release_id)
        return path.read_bytes() if path.is_file() else None

    def _replace(self, path: Path, data: bytes, *, mode: int) -> None:
        if path.is_file() and path.read_bytes() == data:
            return
        write_bytes_atomic(path, data, mode=mode)

    def _unit_context(self, host_plist: bytes | None, installed: dict[str, str]) -> UnitSpecContext:
        spec = self.spec
        home = Path(spec.host_home).resolve()
        config_path = Path(spec.config_path).resolve()
        deploy = read_configured_deploy(config_path)
        node = spec.node_name or read_configured_node(config_path) or ""
        python_value = spec.python_bin or (str(deploy.python_bin) if deploy is not None else None)
        extra_path = spec.extra_path or (
            deploy.extra_path if deploy is not None else DEFAULT_EXTRA_PATH
        )
        node_bin_value = spec.node_bin or (
            str(deploy.node_bin) if deploy is not None and deploy.node_bin is not None else None
        )
        credentials_value = spec.credentials_file or read_configured_credentials_file(
            config_path, home=home
        )
        return UnitSpecContext(
            host_home=home,
            user_home=Path(spec.user_home).resolve(),
            config_path=config_path,
            node=node,
            host_label=spec.host_label,
            python_bin=Path(python_value) if python_value else _FALLBACK_PYTHON_BIN,
            agents_dir=self.agents_dir(),
            web_label=installed.get("web", spec.web_label),
            web_port=spec.web_port,
            browser_port=spec.browser_port,
            node_bin=Path(node_bin_value) if node_bin_value else None,
            extra_path=extra_path,
            credentials_file=Path(credentials_value) if credentials_value else None,
            host_plist=host_plist,
        )

    def _rendered_units(
        self, installed: dict[str, str], host_plist: bytes | None
    ) -> tuple[UnitSpec, ...]:
        context = self._unit_context(host_plist, installed)
        kinds = ["host"]
        if "web" in installed:
            kinds.append("web")
        kinds.extend(kind for kind in SIDECAR_MODULES if kind in installed)
        return tuple(render_unit_spec(kind, context, uid=self.spec.uid) for kind in kinds)

    def install_units(self, release_dir: Path, units: Sequence[UnitSpec]) -> None:
        """Install the release's entrypoints and every rendered unit spec."""
        for source in sorted((release_dir / _ENTRYPOINT_SOURCE).glob("*_entry.py")):
            self._replace(self.layout.bin_dir / source.name, source.read_bytes(), mode=0o755)
        for unit in units:
            self.supervisor.install(unit)

    def _wait_for_drain(self) -> None:
        deadline = self.monotonic() + max(0.0, self.spec.drain_timeout_s)
        while (running := count_running_turns(self.layout.host_home)) > 0:
            if self.monotonic() >= deadline:
                raise TimeoutError(f"Drain timeout exceeded with {running} active turn(s) running")
            self.sleep(0.5)

    def quiesce(self) -> None:
        """Ask the host to stop admitting turns; pre-quiesce daemons fall back to polling."""
        spec = self.spec
        token = read_local_token(Path(spec.config_path), spec.local_token_file)
        url = f"http://127.0.0.1:{spec.port}/host-local/quiesce"
        started = self.clock().timestamp()
        request = HostQuiesceRequest(timeout_s=spec.drain_timeout_s)
        body: dict[str, object] = {}
        try:
            status, body = self.http_post(
                url,
                request.model_dump(mode="json", exclude_defaults=True),
                token,
                spec.drain_timeout_s + 5.0,
            )
        except OSError:
            status = 0
        if status == 200:
            try:
                reply = HostQuiesceReply.model_validate(body)
            except ValidationError as exc:
                raise RuntimeError("host quiesce reply does not match its contract") from exc
            self.quiesce_started_at = _parse_ts(reply.quiesce_started_at) or started
        elif status in (0, 404):
            self._wait_for_drain()
        else:
            raise RuntimeError(f"host quiesce rejected (http {status})")

    def _ready_at(self) -> float | None:
        spec = self.spec
        token = read_local_token(Path(spec.config_path), spec.local_token_file)
        request = HostQuiesceRequest(status_only=True)
        try:
            status, body = self.http_post(
                f"http://127.0.0.1:{spec.port}/host-local/quiesce",
                request.model_dump(mode="json", exclude_defaults=True),
                token,
                5.0,
            )
        except OSError:
            return None
        if status != 200:
            return None
        try:
            reply = HostQuiesceReply.model_validate(body)
        except ValidationError:
            return None
        return _parse_ts(reply.ready_at)

    def host_healthy(self, expected_sha: str | None) -> bool:
        """One probe of the host's local and browser `/healthz`, at `expected_sha` when given."""
        spec = self.spec
        urls = [f"http://127.0.0.1:{spec.port}/healthz"]
        if spec.browser_port is not None:
            urls.append(f"http://127.0.0.1:{spec.browser_port}/healthz")
        results = [self.probe_health(url, 2.0) for url in urls]
        return all(ok and (expected_sha is None or sha == expected_sha) for ok, sha in results)

    def wait_host_healthy(self, expected_sha: str | None) -> bool:
        deadline = self.monotonic() + self.spec.health_timeout_s
        while not self.host_healthy(expected_sha):
            if self.monotonic() >= deadline:
                return False
            self.sleep(0.25)
        return True

    def web_healthy(self, label: str, release: Path) -> bool:
        return web_serves_release(
            ServiceRef(label, self.spec.uid),
            supervisor=self.supervisor,
            port=self.spec.web_port,
            release=release,
            run_subprocess=self.run,
            probe_url=self.probe_url,
        )

    def wait_web_ready(self, label: str, release: Path) -> bool:
        deadline = self.monotonic() + self.spec.web_health_timeout_s
        while not self.web_healthy(label, release):
            if self.monotonic() >= deadline:
                return False
            self.sleep(0.25)
        return True

    def restart(self, label: str, release: Path) -> None:
        old_pid = self.supervisor.reload(
            ServiceRef(label, self.spec.uid),
            unit_path=self.agents_dir() / f"{label}.plist",
            timeout_s=_RELOAD_EXIT_TIMEOUT_S,
            phase=self.recorder.stage,
        )
        if label.startswith(BRIDGE_PLIST_PREFIX):
            self.wait_bridge_ready(label, release, old_pid)

    def recheck_bridge_pid(self, service: ServiceRef, pid: int) -> bool | None:
        for delay in (_BRIDGE_PID_RECHECK_S, 0.25, 0.25):
            self.sleep(delay)
            result = bridge_pid_matches(service, pid, supervisor=self.supervisor)
            if result is not None:
                return result
        return None

    def wait_bridge_ready(self, label: str, release: Path, old_pid: int | None) -> None:
        service = ServiceRef(label, self.spec.uid)
        with self.recorder.stage("bridge_ready") as meta:
            meta.update({"label": label, "release": release.name})
            deadline = self.monotonic() + self.spec.health_timeout_s
            while (
                pid := bridge_release_pid(
                    service,
                    supervisor=self.supervisor,
                    release=release,
                    old_pid=old_pid,
                    run_subprocess=self.run,
                )
            ) is None:
                if self.monotonic() >= deadline:
                    raise RuntimeError(f"bridge {label} did not start from {release.name}")
                self.sleep(0.25)
            # A PID can appear before Python imports the bridge. Check its entry module with the
            # same release interpreter without calling the CLI or depending on the provider.
            code, output = self.run(
                [
                    str(release / ".venv/bin/python"),
                    "-E",
                    "-B",
                    "-c",
                    "import services.external_bridge.__main__",
                ],
                None,
                cwd=release,
            )
            if code != 0:
                raise RuntimeError(
                    f"bridge {label} could not import from {release.name}: {output.strip()}"
                )
            rechecked = self.recheck_bridge_pid(service, pid)
            if rechecked is False:
                raise RuntimeError(f"bridge {label} exited during startup from {release.name}")
            if rechecked is None:
                _log.warning("Could not recheck the startup PID of bridge %s", label)
            meta["pid"] = pid

    def wait_sidecar(self, label: str) -> bool:
        service = ServiceRef(label, self.spec.uid)
        deadline = self.monotonic() + self.spec.health_timeout_s
        while self.supervisor.status(service).pid is None:
            if self.monotonic() >= deadline:
                return False
            self.sleep(0.25)
        return True

    def verify(self, installed: dict[str, str], release: Path) -> dict[str, float | None]:
        """Restart the installed services and check each one."""
        metrics: dict[str, float | None] = {
            "host_downtime_external_s": 0.0,
            "host_downtime_internal_s": 0.0,
        }
        for kind, label in installed.items():
            started = self.monotonic()
            self.restarted.append(kind)
            self.restart(label, release)
            if kind == "host":
                self.quiesced = False
                with self.recorder.stage("healthz") as meta:
                    if not self.wait_host_healthy(self.spec.commit_sha):
                        meta["status"] = "failed"
                        raise RuntimeError("host health probe failed")
                metrics["host_downtime_external_s"] = round(self.monotonic() - started, 3)
                ready = self._ready_at()
                began = self.quiesce_started_at
                metrics["host_downtime_internal_s"] = (
                    round(ready - began, 3) if ready is not None and began is not None else None
                )
            elif kind == "web":
                with self.recorder.stage("web_ready") as meta:
                    meta.update({"port": self.spec.web_port, "release": release.name})
                    if not self.wait_web_ready(label, release):
                        meta["status"] = "failed"
                        raise RuntimeError(
                            f"web did not serve /login from {release.name} with HTTP 200"
                        )
            elif not label.startswith(BRIDGE_PLIST_PREFIX) and not self.wait_sidecar(label):
                raise RuntimeError(f"sidecar {kind} is not running after restart")
        return metrics

    def plan_diff(self, prior: Path | None) -> dict[str, object]:
        spec = self.spec
        with self.recorder.stage("diff"):
            changed = self.diff_paths(
                self.layout.host_home,
                previous_release_id=prior.name if prior else None,
                release_id=spec.release_id,
                run=self.run,
            )
        return {
            "changed_paths_count": None if changed is None else len(changed),
            "host_plist_reloaded": self.host_plist is not None,
        }

    def stop_admitting(self) -> None:
        """Quiesce the host unless forced."""
        if not self.spec.force:
            with self.recorder.stage("quiesce"):
                self.quiesce()
            self.quiesced = True

    def point_cli_entry(self) -> None:
        try:
            _ = point_path_entry(Path(self.spec.user_home), self.layout.current_link)
        except OSError:
            _log.warning("Could not point the PATH meiva entry at current", exc_info=True)

    def run_activation(self) -> tuple[DeployResult, dict[str, object]]:
        """Flip, restart and check; any failure raises and leaves the host where it stopped."""
        spec, layout = self.spec, self.layout
        release_dir = layout.releases_dir / spec.release_id
        if not release_dir.is_dir():
            raise FileNotFoundError(f"Staged release not found: {release_dir}")
        prior = read_symlink_target(layout.current_link)
        installed = self.installed()
        host_plist = self.derived_host_plist()
        if host_plist is not None:
            self.host_plist = self.agents_dir() / f"{spec.host_label}.plist"
        units = self._rendered_units(installed, host_plist)
        extra = self.plan_diff(prior)
        self.stop_admitting()
        if prior is not None and prior != release_dir:
            atomic_symlink(layout.previous_link, prior)
        atomic_symlink(layout.current_link, release_dir)
        self.point_cli_entry()
        self.install_units(release_dir, units)
        extra.update(self.verify(installed, release_dir))
        extra["restarted_services"] = list(self.restarted)
        return self.result("active", f"Activated release {spec.release_id}"), extra

    def result(self, status: str, message: str) -> DeployResult:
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
    diff_paths: DiffFn = diff_release_paths,
    spec_path: Path | None = None,
    echo: EchoSink | None = None,
    prune: PruneFn = prune_superseded,
) -> DeployResult:
    layout = HostLayout(Path(spec.host_home).resolve())
    status_path = layout.deploy_runs_dir / f"{spec.release_id}.json"
    recorder = StageRecorder(
        release_id=spec.release_id,
        leg="activate",
        clock=clock,
        monotonic=monotonic,
        status_path=status_path,
        echo=echo,
    )
    try:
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
                recorder=recorder,
                diff_paths=diff_paths,
                status_path=status_path,
            )
            try:
                result, extra = activation.run_activation()
            except Exception as exc:
                _log.warning(
                    "Update to %s failed and stays where it stopped: %s", spec.release_id, exc
                )
                result = activation.result("failed", str(exc))
                extra = {
                    "restarted_services": list(activation.restarted),
                    "failed_service": activation.restarted[-1] if activation.restarted else None,
                    "quiesced": activation.quiesced,
                }
            ok = result.status == "active"
            recorder.flush()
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
                    recorder=recorder,
                    status_path=status_path,
                    prune=prune,
                )
            return result
    finally:
        if spec_path is not None:
            spec_path.unlink(missing_ok=True)
        if spec.plist_path is not None:
            supervisor.remove(
                ServiceRef(spec.deploy_label, spec.uid), unit_path=Path(spec.plist_path)
            )


_ACTIVATE_SPEC_ADAPTER = TypeAdapter(ActivateSpec)


def load_activate_spec(spec_path: Path) -> ActivateSpec:
    return _ACTIVATE_SPEC_ADAPTER.validate_json(spec_path.read_bytes())


def write_activate_spec(spec_path: Path, spec: ActivateSpec) -> None:
    write_text_atomic(spec_path, json.dumps(asdict(spec), indent=2) + "\n", mode=0o600)


class _UpdaterArgs(argparse.Namespace):
    spec: Path


def _echo_event(line: str) -> None:
    _ = sys.stdout.write(line + "\n")
    _ = sys.stdout.flush()


def main(argv: Sequence[str]) -> int:
    configure_deploy_logging()
    parser = argparse.ArgumentParser(description="Transient launchd release updater.")
    _ = parser.add_argument("--spec", type=Path, required=True)
    args = _UpdaterArgs()
    _ = parser.parse_args(list(argv), namespace=args)
    _ = os.environ.setdefault("PATH", DEFAULT_EXTRA_PATH)
    spec = load_activate_spec(args.spec)
    supervisor = select_deployment(
        platform=Platform.current().system,
        run_subprocess=default_run_subprocess,
        sleep=time.sleep,
        monotonic=time.monotonic,
    )
    result = run_transient_update(
        spec,
        clock=lambda: datetime.now(UTC),
        monotonic=time.monotonic,
        sleep=time.sleep,
        supervisor=supervisor,
        spec_path=args.spec,
        echo=_echo_event,
    )
    _ = sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    return 0 if result.status == "active" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
