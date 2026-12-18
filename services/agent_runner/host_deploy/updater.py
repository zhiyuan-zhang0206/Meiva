"""Transient launchd updater: flips the single release tree and restarts only affected services."""

from __future__ import annotations

import argparse
import json
import logging
import os
import plistlib
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from .config import DEFAULT_EXTRA_PATH
from .contracts import (
    ActivateSpec,
    Clock,
    DeployResult,
    HealthProbe,
    HostLayout,
    Monotonic,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    deploy_decision_path,
    read_deploy_decision,
)
from .deploy_prune import PruneFn, prune_superseded, run_post_active_prune
from .deploy_timings import (
    EchoSink,
    StageRecorder,
    configure_deploy_logging,
    install_otlp_exporter_if_configured,
)
from .fs_ops import (
    atomic_symlink,
    copy_file_atomic,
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
    bootout_launchd_agent,
    graceful_restart_launchd_service,
    is_launchd_service_running,
    parse_launchctl_arguments,
    reload_launchd_agent,
)
from .meiva_entry import point_path_entry
from .node_deploy import (
    HttpPost,
    count_running_turns,
    create_activation_backups,
    default_http_post,
    host_plist_path,
    read_local_token,
)
from .plist import affected_services, discover_installed_services

_log = logging.getLogger(__name__)

DiffFn = Callable[..., tuple[str, ...] | None]

# While a healthy release waits for the fleet commit: how often it looks, and how many health
# probes in a row may fail before it flips back on its own.
_COMMIT_POLL_S = 0.5
_HEALTH_FAILURES_TO_ROLL_BACK = 3

# The stdlib-only launchers every unit plist runs; a release ships them, activation installs them.
_ENTRYPOINT_SOURCE = Path("scripts") / "host_ops" / "host_deploy"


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
        self.http_post, self.recorder, self.diff_paths = http_post, recorder, diff_paths
        self.status_path = status_path
        self.quiesce_started_at: float | None = None
        # The host plist to reload the host from (bootout and bootstrap) instead of a signal restart.
        self.host_plist: Path | None = None
        # Files activation replaced, with their backups (None: the file did not exist before).
        self.replaced: list[tuple[Path, Path | None]] = []

    def agents_dir(self) -> Path:
        spec = self.spec
        if spec.launch_agents_dir:
            return Path(spec.launch_agents_dir)
        return Path(spec.user_home) / "Library" / "LaunchAgents"

    def installed(self) -> dict[str, str]:
        spec = self.spec
        if not spec.node_name:
            return {"host": spec.host_label, **({"web": spec.web_label} if spec.web_label else {})}
        return discover_installed_services(
            self.agents_dir(), spec.node_name, host_label=spec.host_label, web_label=spec.web_label
        )

    def derived_host_plist(self) -> bytes | None:
        """The host plist prepare derived with this release (`host preflight`), when there is one."""
        path = host_plist_path(self.layout, self.spec.release_id)
        return path.read_bytes() if path.is_file() else None

    def host_plist_stale(self, derived: bytes) -> bool:
        """Whether the installed host plist, or the job launchd loaded from it, is not `derived`."""
        installed = self.agents_dir() / f"{self.spec.host_label}.plist"
        if not installed.is_file() or installed.read_bytes() != derived:
            return True
        code, out = self.run(
            ["launchctl", "print", f"gui/{self.spec.uid}/{self.spec.host_label}"], None
        )
        loaded = parse_launchctl_arguments(out) if code == 0 else None
        doc = object_of(plistlib.loads, derived)
        wanted = doc.get("ProgramArguments") if is_object_dict(doc) else None
        return loaded is not None and list(loaded) != wanted

    def _replace(self, path: Path, data: bytes, *, mode: int) -> None:
        if path.is_file() and path.read_bytes() == data:
            return
        backup: Path | None = None
        if path.is_file():
            backup = self.layout.backups_dir / self.spec.release_id / "units" / path.name
            backup.parent.mkdir(parents=True, exist_ok=True)
            copy_file_atomic(path, backup)
        write_bytes_atomic(path, data, mode=mode)
        self.replaced.append((path, backup))

    def install_units(self, release_dir: Path, host_plist: bytes | None) -> None:
        """Install the release's entrypoints and, when the host reloads, its derived host plist."""
        for source in sorted((release_dir / _ENTRYPOINT_SOURCE).glob("*_entry.py")):
            self._replace(self.layout.bin_dir / source.name, source.read_bytes(), mode=0o755)
        if host_plist is not None and self.host_plist is not None:
            self._replace(self.host_plist, host_plist, mode=0o600)

    def restore_units(self) -> None:
        for path, backup in reversed(self.replaced):
            try:
                if backup is None:
                    path.unlink(missing_ok=True)
                else:
                    copy_file_atomic(backup, path)
            except OSError:
                _log.warning("Could not restore %s", path, exc_info=True)
        self.replaced.clear()

    def _wait_for_drain(self) -> None:
        deadline = self.monotonic() + max(0.0, self.spec.drain_timeout_s)
        config = Path(self.spec.config_path)
        while (running := count_running_turns(self.layout.host_home, config)) > 0:
            if self.monotonic() >= deadline:
                raise TimeoutError(f"Drain timeout exceeded with {running} active turn(s) running")
            self.sleep(0.5)

    def quiesce(self) -> None:
        """Ask the host to stop admitting turns; pre-quiesce daemons fall back to polling."""
        spec = self.spec
        token = read_local_token(Path(spec.config_path), spec.local_token_file)
        url = f"http://127.0.0.1:{spec.port}/host-local/quiesce"
        started = self.clock().timestamp()
        body: dict[str, object] = {}
        try:
            status, body = self.http_post(
                url, {"timeout_s": spec.drain_timeout_s}, token, spec.drain_timeout_s + 5.0
            )
        except OSError:
            status = 0
        if status == 200:
            self.quiesce_started_at = _parse_ts(body.get("quiesce_started_at")) or started
        elif status in (0, 404):
            self._wait_for_drain()
        else:
            raise RuntimeError(f"host quiesce rejected (http {status})")

    def _ready_at(self) -> float | None:
        spec = self.spec
        token = read_local_token(Path(spec.config_path), spec.local_token_file)
        try:
            status, body = self.http_post(
                f"http://127.0.0.1:{spec.port}/host-local/quiesce",
                {"status_only": True},
                token,
                5.0,
            )
        except OSError:
            return None
        return _parse_ts(body.get("ready_at")) if status == 200 else None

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

    def await_commit(self, extra: dict[str, object], *, expected_sha: str | None) -> None:
        """Hold the healthy release until the controller commits the fleet; raise to flip back.

        The controller commits only when every host reports healthy, and sends rollback to every
        host when any fails. Without either within `commit_timeout_s`, or when health fails here
        meanwhile, this host flips back on its own: the fleet is all on the new release or none.
        `expected_sha` is the commit the host must report, None when the host kept running.
        """
        spec = self.spec
        if spec.commit_timeout_s is None:
            return
        write_deploy_status(
            self.status_path,
            DeployResult(
                release_id=spec.release_id,
                status="activating",
                current_target=str(read_symlink_target(self.layout.current_link)),
                previous_target=str(read_symlink_target(self.layout.previous_link)),
                backup_dir=None,
                message=f"{spec.release_id} is healthy; waiting for the fleet commit",
            ),
            now=self.clock(),
            extra={"commit_sha": spec.commit_sha, **extra, "phase": "awaiting_commit"},
        )
        deadline = self.monotonic() + spec.commit_timeout_s
        failures = 0
        with self.recorder.stage("await_commit"):
            while (decision := read_deploy_decision(self.layout, spec.release_id)) != "commit":
                if decision == "rollback":
                    raise RuntimeError("the controller rolled the fleet back")
                failures = 0 if self.host_healthy(expected_sha) else failures + 1
                if failures >= _HEALTH_FAILURES_TO_ROLL_BACK:
                    raise RuntimeError("host health failed while waiting for the fleet commit")
                if self.monotonic() >= deadline:
                    raise RuntimeError(f"no fleet commit within {spec.commit_timeout_s:g}s")
                self.sleep(_COMMIT_POLL_S)

    def wait_web_ready(self) -> bool:
        deadline = self.monotonic() + self.spec.web_health_timeout_s
        url = f"http://127.0.0.1:{self.spec.web_port}/login"
        while not self.probe_url(url, 2.0):
            if self.monotonic() >= deadline:
                return False
            self.sleep(0.25)
        return True

    def restart(self, label: str) -> None:
        if label == self.spec.host_label and self.host_plist is not None:
            reload_launchd_agent(
                uid=self.spec.uid,
                label=label,
                plist_path=self.host_plist,
                run_subprocess=self.run,
                sleep=self.sleep,
                monotonic=self.monotonic,
                phase=self.recorder.stage,
            )
            return
        graceful_restart_launchd_service(
            f"gui/{self.spec.uid}/{label}",
            run_subprocess=self.run,
            sleep=self.sleep,
            monotonic=self.monotonic,
            graceful_timeout_s=30.0,
            phase=self.recorder.stage,
        )

    def verify(
        self, restarted: Sequence[str], installed: dict[str, str]
    ) -> dict[str, float | None]:
        """Restart `restarted` services and check each; raises on any failure."""
        metrics: dict[str, float | None] = {
            "host_downtime_external_s": 0.0,
            "host_downtime_internal_s": 0.0,
        }
        for kind in restarted:
            started = self.monotonic()
            self.restart(installed[kind])
            if kind == "host":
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
                    if not self.wait_web_ready():
                        meta["status"] = "failed"
                        raise RuntimeError("web did not serve /login in time")
            else:
                target = f"gui/{self.spec.uid}/{installed[kind]}"
                if not is_launchd_service_running(target, run_subprocess=self.run):
                    raise RuntimeError(f"sidecar {kind} is not running after restart")
        return metrics

    def rollback(
        self,
        prior: Path | None,
        prior_previous: Path | None,
        restarted: Sequence[str],
        installed: dict[str, str],
    ) -> None:
        self.restore_units()
        if prior is None:
            return
        atomic_symlink(self.layout.current_link, prior)
        if prior_previous is not None:
            atomic_symlink(self.layout.previous_link, prior_previous)
        for kind in restarted:
            try:
                self.restart(installed[kind])
            except Exception:
                _log.warning("Rollback restart of %s failed", kind, exc_info=True)
        if "host" in restarted:
            _ = self.wait_host_healthy(None)

    def plan_restarts(
        self, installed: dict[str, str], prior: Path | None
    ) -> tuple[tuple[str, ...], dict[str, object], bytes | None]:
        """The services to restart, the record of that choice, and the host plist to install.

        The release diff picks the services; a derived host plist that differs from the installed
        one (or from the job launchd loaded) restarts the host too, and a restarted host is then
        reloaded from that plist.
        """
        spec = self.spec
        with self.recorder.stage("diff"):
            changed = self.diff_paths(
                self.layout.host_home,
                previous_release_id=prior.name if prior else None,
                release_id=spec.release_id,
                run=self.run,
            )
        restarted = affected_services(changed, installed.keys(), force_restart_all=spec.force)
        host_plist = self.derived_host_plist() if "host" in installed else None
        if host_plist is not None and "host" not in restarted and self.host_plist_stale(host_plist):
            restarted = ("host", *restarted)
        if host_plist is not None and "host" in restarted:
            self.host_plist = self.agents_dir() / f"{installed['host']}.plist"
        extra: dict[str, object] = {
            "restarted_services": list(restarted),
            "skipped_services": [k for k in installed if k not in restarted],
            "changed_paths_count": None if changed is None else len(changed),
            "host_plist_reloaded": self.host_plist is not None,
        }
        return restarted, extra, host_plist

    def stop_admitting_and_back_up(self) -> Path:
        """Quiesce the host (unless forced) and take the activation backups."""
        spec = self.spec
        if not spec.force:
            with self.recorder.stage("quiesce"):
                self.quiesce()
        with self.recorder.stage("backup") as meta:
            backup_dir, agent_dbs = create_activation_backups(
                self.layout.host_home,
                Path(spec.config_path),
                spec.release_id,
                backup_host_db=spec.backup_host_db,
                darwin=spec.darwin,
            )
            meta["backed_up_agent_dbs"] = agent_dbs
        return backup_dir

    def run_activation(self) -> tuple[DeployResult, dict[str, object]]:
        spec, layout = self.spec, self.layout
        release_dir = layout.releases_dir / spec.release_id
        if not release_dir.is_dir():
            raise FileNotFoundError(f"Staged release not found: {release_dir}")
        installed = self.installed()
        prior = read_symlink_target(layout.current_link)
        prior_previous = read_symlink_target(layout.previous_link)
        restarted, extra, host_plist = self.plan_restarts(installed, prior)
        backup_dir = self.stop_admitting_and_back_up() if "host" in restarted else None
        if prior is not None:
            atomic_symlink(layout.previous_link, prior)
        atomic_symlink(layout.current_link, release_dir)
        try:
            _ = point_path_entry(Path(spec.user_home), layout.current_link)
        except OSError:
            _log.warning("Could not point the PATH meiva entry at current", exc_info=True)
        try:
            self.install_units(release_dir, host_plist)
            extra.update(self.verify(restarted, installed))
            self.await_commit(extra, expected_sha=spec.commit_sha if "host" in restarted else None)
            status, message = "active", f"Activated release {spec.release_id}"
        except Exception as exc:
            _log.warning("Activation of %s failed: %s", spec.release_id, exc)
            self.rollback(prior, prior_previous, restarted, installed)
            status, message = "rolled_back", f"{spec.release_id} rolled back: {exc}"
        cur, prev = (
            read_symlink_target(layout.current_link),
            read_symlink_target(layout.previous_link),
        )
        result = DeployResult(
            release_id=spec.release_id,
            status=status,
            current_target=str(cur) if cur else None,
            previous_target=str(prev) if prev else None,
            backup_dir=str(backup_dir) if backup_dir else None,
            message=message,
        )
        return result, extra


def run_transient_update(
    spec: ActivateSpec,
    *,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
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
    cur, prev = read_symlink_target(layout.current_link), read_symlink_target(layout.previous_link)
    base_extra: dict[str, object] = {"commit_sha": spec.commit_sha}
    write_deploy_status(
        status_path,
        DeployResult(
            release_id=spec.release_id,
            status="activating",
            current_target=str(cur) if cur else None,
            previous_target=str(prev) if prev else None,
            backup_dir=None,
            message=f"Activating release {spec.release_id}",
        ),
        now=clock(),
        extra=base_extra,
    )
    try:
        activation = _Activation(
            spec,
            clock=clock,
            monotonic=monotonic,
            sleep=sleep,
            run_subprocess=run_subprocess,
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
            result = DeployResult(
                release_id=spec.release_id,
                status="failed",
                current_target=str(cur) if cur else None,
                previous_target=str(prev) if prev else None,
                backup_dir=None,
                message=str(exc),
            )
            extra = {}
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
                spec, activation.layout, recorder=recorder, status_path=status_path, prune=prune
            )
        return result
    finally:
        deploy_decision_path(layout, spec.release_id).unlink(missing_ok=True)
        Path(spec.plist_path).unlink(missing_ok=True)
        if spec_path is not None:
            spec_path.unlink(missing_ok=True)
        _ = bootout_launchd_agent(
            uid=spec.uid, label=spec.deploy_label, run_subprocess=run_subprocess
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
    flush_telemetry = install_otlp_exporter_if_configured(os.environ)
    spec = load_activate_spec(args.spec)
    try:
        result = run_transient_update(
            spec,
            clock=lambda: datetime.now(UTC),
            monotonic=time.monotonic,
            sleep=time.sleep,
            spec_path=args.spec,
            echo=_echo_event,
        )
    finally:
        flush_telemetry()
    _ = sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    return 0 if result.status == "active" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
