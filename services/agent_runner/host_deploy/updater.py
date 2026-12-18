"""Transient launchd updater: flips the single release tree and restarts its managed services."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from base.native_process.os_platform import file_lock

from .config import DEFAULT_EXTRA_PATH
from .contracts import (
    AWAITING_COMMIT,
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
    rollback_run_id,
)
from .deploy_prune import PruneFn, prune_superseded, run_post_active_prune
from .deploy_timings import (
    EchoSink,
    StageRecorder,
    configure_deploy_logging,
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
    bridge_pid_matches,
    bridge_release_pid,
    is_launchd_service_running,
    reload_launchd_agent,
    stop_launchd_agent,
    web_serves_release,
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
from .plist import BRIDGE_PLIST_PREFIX, discover_bridge_labels, discover_installed_services

_log = logging.getLogger(__name__)

DiffFn = Callable[..., tuple[str, ...] | None]

# While a healthy release waits for the fleet commit: how often it looks, and how many health
# probes in a row may fail before it flips back on its own.
_COMMIT_POLL_S = 0.5
_BRIDGE_PID_RECHECK_S = 1.0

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


def _restore_link(link: Path, target: Path | None) -> None:
    if target is None:
        link.unlink(missing_ok=True)
    else:
        atomic_symlink(link, target)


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
        self.restoring_older = spec.manual_rollback or spec.rollback_from is not None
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
        installed = (
            discover_installed_services(
                self.agents_dir(),
                spec.node_name,
                host_label=spec.host_label,
                web_label=spec.web_label,
            )
            if spec.node_name
            else {"host": spec.host_label, **({"web": spec.web_label} if spec.web_label else {})}
        )
        if "host" not in installed or (spec.web_label is not None and "web" not in installed):
            raise RuntimeError("configured host or web LaunchAgent plist is missing")
        bridges = discover_bridge_labels(
            self.agents_dir(),
            self.layout.host_home,
            default_home=Path(spec.user_home) / ".meiva" / "host",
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

    def restore_units(self) -> list[str]:
        failures: list[str] = []
        for path, backup in reversed(self.replaced):
            try:
                if backup is None:
                    path.unlink(missing_ok=True)
                else:
                    copy_file_atomic(backup, path)
            except OSError:
                failures.append(path.name)
                _log.warning("Could not restore %s", path, exc_info=True)
        self.replaced.clear()
        return failures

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

    def await_commit(
        self, extra: dict[str, object], *, release: Path, web_label: str | None
    ) -> None:
        """Hold the verified release until the controller commits the fleet."""
        spec = self.spec
        if spec.commit_timeout_s is None:
            return
        waiting = DeployResult(
            release_id=spec.release_id,
            status="activating",
            current_target=str(read_symlink_target(self.layout.current_link)),
            previous_target=str(read_symlink_target(self.layout.previous_link)),
            backup_dir=None,
            message=f"{spec.release_id} is waiting for the fleet decision",
        )

        def report_health(*, healthy: bool) -> None:
            write_deploy_status(
                self.status_path,
                waiting,
                now=self.clock(),
                extra={
                    "commit_sha": spec.commit_sha,
                    **extra,
                    "phase": AWAITING_COMMIT,
                    "healthy": healthy,
                    "message": waiting.message
                    if healthy
                    else "host or web health failed while waiting for the fleet decision",
                },
            )

        report_health(healthy=True)
        last_health = True
        deadline = self.monotonic() + spec.commit_timeout_s
        with self.recorder.stage("await_commit"):
            while True:
                decision = read_deploy_decision(self.layout, spec.release_id)
                if decision == "commit":
                    return
                if decision == "rollback":
                    raise RuntimeError("the controller rolled the fleet back")
                healthy = self.host_healthy(spec.commit_sha) and (
                    web_label is None or self.web_healthy(web_label, release)
                )
                if healthy != last_health:
                    report_health(healthy=healthy)
                    last_health = healthy
                if self.monotonic() >= deadline:
                    raise RuntimeError(f"no fleet decision within {spec.commit_timeout_s:g}s")
                self.sleep(_COMMIT_POLL_S)

    def web_healthy(self, label: str, release: Path) -> bool:
        return web_serves_release(
            f"gui/{self.spec.uid}/{label}",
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

    def restart(self, label: str, release: Path, *, tolerate_bridge_failure: bool = False) -> None:
        bridge = label.startswith(BRIDGE_PLIST_PREFIX)
        plist = self.agents_dir() / f"{label}.plist"
        try:
            old_pid = reload_launchd_agent(
                uid=self.spec.uid,
                label=label,
                plist_path=plist,
                run_subprocess=self.run,
                sleep=self.sleep,
                monotonic=self.monotonic,
                phase=self.recorder.stage,
            )
            if bridge:
                self.wait_bridge_ready(label, release, old_pid)
        except Exception as error:
            if not (bridge and tolerate_bridge_failure):
                raise
            domain = f"gui/{self.spec.uid}"
            _log.warning(
                "Bridge %s could not restart on rollback to %s (%s). "
                "Restore the previous bridge plist at %s, then run "
                "`launchctl bootout %s` and `launchctl bootstrap %s %s`.",
                label,
                release.name,
                error,
                plist,
                shlex.quote(f"{domain}/{label}"),
                domain,
                shlex.quote(str(plist)),
            )

    def recheck_bridge_pid(self, target: str, pid: int) -> bool | None:
        for delay in (_BRIDGE_PID_RECHECK_S, 0.25, 0.25):
            self.sleep(delay)
            result = bridge_pid_matches(target, pid, run_subprocess=self.run)
            if result is not None:
                return result
        return None

    def wait_bridge_ready(self, label: str, release: Path, old_pid: int | None) -> None:
        target = f"gui/{self.spec.uid}/{label}"
        with self.recorder.stage("bridge_ready") as meta:
            meta.update({"label": label, "release": release.name})
            deadline = self.monotonic() + self.spec.health_timeout_s
            while (
                pid := bridge_release_pid(
                    target, release=release, old_pid=old_pid, run_subprocess=self.run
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
            rechecked = self.recheck_bridge_pid(target, pid)
            if rechecked is False:
                raise RuntimeError(f"bridge {label} exited during startup from {release.name}")
            if rechecked is None:
                _log.warning("Could not recheck the startup PID of bridge %s", label)
            meta["pid"] = pid

    def wait_sidecar(self, label: str) -> bool:
        target = f"gui/{self.spec.uid}/{label}"
        deadline = self.monotonic() + self.spec.health_timeout_s
        while not is_launchd_service_running(target, run_subprocess=self.run):
            if self.monotonic() >= deadline:
                return False
            self.sleep(0.25)
        return True

    def verify(self, installed: dict[str, str], release: Path) -> dict[str, float | None]:
        """Restart the installed services and check each before commit."""
        metrics: dict[str, float | None] = {
            "host_downtime_external_s": 0.0,
            "host_downtime_internal_s": 0.0,
        }
        for kind, label in installed.items():
            started = self.monotonic()
            self.restart(label, release, tolerate_bridge_failure=self.restoring_older)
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
                    meta.update({"port": self.spec.web_port, "release": release.name})
                    if not self.wait_web_ready(label, release):
                        meta["status"] = "failed"
                        raise RuntimeError(
                            f"web did not serve /login from {release.name} with HTTP 200"
                        )
            elif not label.startswith(BRIDGE_PLIST_PREFIX) and not self.wait_sidecar(label):
                raise RuntimeError(f"sidecar {kind} is not running after restart")
        return metrics

    def rollback(
        self, prior: Path | None, prior_previous: Path | None, installed: dict[str, str]
    ) -> None:
        failures = self.restore_units()
        _restore_link(self.layout.current_link, prior)
        _restore_link(self.layout.previous_link, prior_previous)
        for kind, label in installed.items():
            try:
                if prior is None:
                    stop_launchd_agent(
                        f"gui/{self.spec.uid}/{label}",
                        run_subprocess=self.run,
                        sleep=self.sleep,
                        monotonic=self.monotonic,
                        timeout_s=30.0,
                    )
                else:
                    self.restart(label, prior, tolerate_bridge_failure=not self.restoring_older)
            except Exception:
                failures.append(kind)
                _log.warning("Rollback restart of %s failed", kind, exc_info=True)
        if prior is not None:
            if "host" in installed and not self.wait_host_healthy(None):
                failures.append("host health")
            if (web := installed.get("web")) is not None and not self.wait_web_ready(web, prior):
                failures.append("web health")
            failures.extend(
                kind
                for kind, label in installed.items()
                if kind not in {"host", "web"}
                and not label.startswith(BRIDGE_PLIST_PREFIX)
                and not self.wait_sidecar(label)
            )
        if failures:
            raise RuntimeError("could not restore " + ", ".join(failures))

    def plan_restarts(self, installed: dict[str, str], prior: Path | None) -> dict[str, object]:
        spec = self.spec
        with self.recorder.stage("diff"):
            changed = self.diff_paths(
                self.layout.host_home,
                previous_release_id=prior.name if prior else None,
                release_id=spec.release_id,
                run=self.run,
            )
        return {
            "restarted_services": list(installed),
            "changed_paths_count": None if changed is None else len(changed),
            "host_plist_reloaded": self.host_plist is not None,
        }

    def stop_admitting_and_back_up(self) -> Path:
        """Quiesce the host (unless forced) and take the activation backups."""
        spec = self.spec
        if not spec.force:
            with self.recorder.stage("quiesce"):
                self.quiesce()
        with self.recorder.stage("backup"):
            return create_activation_backups(
                self.layout.host_home,
                Path(spec.config_path),
                spec.release_id,
                backup_host_db=spec.backup_host_db,
                darwin=spec.darwin,
            )

    def point_cli_entry(self) -> None:
        try:
            _ = point_path_entry(Path(self.spec.user_home), self.layout.current_link)
        except OSError:
            _log.warning("Could not point the PATH meiva entry at current", exc_info=True)

    def run_activation(self) -> tuple[DeployResult, dict[str, object]]:
        spec, layout = self.spec, self.layout
        release_dir = layout.releases_dir / spec.release_id
        if not release_dir.is_dir():
            raise FileNotFoundError(f"Staged release not found: {release_dir}")
        prior = read_symlink_target(layout.current_link)
        prior_previous = read_symlink_target(layout.previous_link)
        if spec.rollback_from is not None and (
            prior != layout.releases_dir / spec.rollback_from or prior_previous != release_dir
        ):
            raise RuntimeError("release pointers changed before fleet rollback")
        installed = self.installed()
        host_plist = self.derived_host_plist()
        if host_plist is not None:
            self.host_plist = self.agents_dir() / f"{spec.host_label}.plist"
        extra = self.plan_restarts(installed, prior)
        backup_dir = self.stop_admitting_and_back_up()
        try:
            if prior is not None and prior != release_dir:
                atomic_symlink(layout.previous_link, prior)
            atomic_symlink(layout.current_link, release_dir)
            self.point_cli_entry()
            self.install_units(release_dir, host_plist)
            extra.update(self.verify(installed, release_dir))
            self.await_commit(extra, release=release_dir, web_label=installed.get("web"))
            status, message = "active", f"Activated release {spec.release_id}"
        except Exception as exc:
            _log.warning("Activation of %s failed: %s", spec.release_id, exc)
            try:
                self.rollback(prior, prior_previous, installed)
            except Exception as rollback_exc:
                status, message = "failed", f"{exc}; rollback failed: {rollback_exc}"
            else:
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
    run_id = spec.release_id if spec.rollback_from is None else rollback_run_id(spec.rollback_from)
    status_path = layout.deploy_runs_dir / f"{run_id}.json"
    recorder = StageRecorder(
        release_id=run_id,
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
                    release_id=run_id,
                    status="activating",
                    current_target=str(cur) if cur else None,
                    previous_target=str(prev) if prev else None,
                    backup_dir=None,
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
                    release_id=run_id,
                    status="failed",
                    current_target=str(cur) if cur else None,
                    previous_target=str(prev) if prev else None,
                    backup_dir=None,
                    message=str(exc),
                )
                extra = {}
            if spec.rollback_from is not None:
                result = _fleet_rollback_result(result, run_id)
            ok = result.status == "active"
            prune_locally = ok and spec.commit_timeout_s is None
            recorder.flush()
            write_deploy_status(
                status_path,
                result,
                now=clock(),
                extra={**base_extra, **extra, "ok": ok, "prune_pending": prune_locally},
            )
            if prune_locally:
                _ = run_post_active_prune(
                    spec.release_id,
                    spec.keep_releases,
                    activation.layout,
                    recorder=recorder,
                    status_path=status_path,
                    prune=prune,
                )
            return result
    finally:
        if spec.plist_path is not None and spec.rollback_from is None:
            deploy_decision_path(layout, spec.release_id).unlink(missing_ok=True)
        if spec_path is not None:
            spec_path.unlink(missing_ok=True)
        if spec.plist_path is not None:
            Path(spec.plist_path).unlink(missing_ok=True)
            _ = bootout_launchd_agent(
                uid=spec.uid, label=spec.deploy_label, run_subprocess=run_subprocess
            )


def _fleet_rollback_result(result: DeployResult, run_id: str) -> DeployResult:
    if result.status == "active":
        return replace(
            result,
            release_id=run_id,
            status="rolled_back",
            message=f"Restored release {result.release_id} after fleet split",
        )
    return replace(
        result, release_id=run_id, status="failed", message=f"Fleet rollback: {result.message}"
    )


_ACTIVATE_SPEC_ADAPTER = TypeAdapter(ActivateSpec)


def load_activate_spec(spec_path: Path) -> ActivateSpec:
    return _ACTIVATE_SPEC_ADAPTER.validate_json(spec_path.read_bytes())


def write_activate_spec(spec_path: Path, spec: ActivateSpec) -> None:
    payload = asdict(spec)
    if spec.rollback_from is None:
        del payload["rollback_from"]
    if not spec.manual_rollback:
        del payload["manual_rollback"]
    write_text_atomic(spec_path, json.dumps(payload, indent=2) + "\n", mode=0o600)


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
    result = run_transient_update(
        spec,
        clock=lambda: datetime.now(UTC),
        monotonic=time.monotonic,
        sleep=time.sleep,
        spec_path=args.spec,
        echo=_echo_event,
    )
    _ = sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    return (
        0
        if result.status == "active"
        or (spec.rollback_from is not None and result.status == "rolled_back")
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
