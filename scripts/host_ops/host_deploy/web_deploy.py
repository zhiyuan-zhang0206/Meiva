from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from .contracts import (
    Clock,
    DeployResult,
    DetachedSpawner,
    Monotonic,
    PruneResult,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    format_release_id,
)
from .fs_ops import (
    atomic_symlink,
    default_probe_url,
    default_run_subprocess,
    default_spawn_detached,
    prune_releases,
    read_symlink_target,
    write_deploy_status,
)
from .launchd import graceful_restart_launchd_service
from .plist import render_web_plist, web_plist_label

_log = logging.getLogger(__name__)
_DEFAULT_WEB_LABEL: Final[str] = "io.meiva.web.local"


def resolve_web_source(source: Path) -> Path:
    resolved = source.resolve()
    if (resolved / ".next" / "BUILD_ID").is_file():
        return resolved
    nested = resolved / "ui" / "web"
    if (nested / ".next" / "BUILD_ID").is_file():
        return nested
    raise FileNotFoundError(f"Next.js build (.next/BUILD_ID) not found under: {resolved}")


def validate_web_release(web_root: Path) -> str:
    resolved = web_root.resolve()
    build_id_path = resolved / ".next" / "BUILD_ID"
    if not build_id_path.is_file():
        raise FileNotFoundError(f"Missing Next.js build manifest: {build_id_path}")
    build_id = build_id_path.read_text(encoding="utf-8").strip()
    if not build_id:
        raise ValueError(f"Empty Next.js BUILD_ID at {build_id_path}")
    next_cli = resolved / "node_modules" / "next" / "dist" / "bin" / "next"
    if not next_cli.is_file():
        raise FileNotFoundError(f"Missing Next.js binary entrypoint: {next_cli}")
    return build_id


@dataclass(slots=True)
class WebDeployer:
    home: Path
    user_home: Path
    port: int = 8290
    gateway_port: int = 8280
    bind_host: str = "127.0.0.1"
    label: str = _DEFAULT_WEB_LABEL
    uid: int | None = None
    clock: Clock = lambda: datetime.now(UTC)
    monotonic: Monotonic = time.monotonic
    sleep: Sleep = time.sleep
    run_subprocess: SubprocessRunner = default_run_subprocess
    probe_url: UrlProbe = default_probe_url
    spawn_detached: DetachedSpawner = default_spawn_detached
    graceful_timeout_s: float = 30.0

    @property
    def web_dir(self) -> Path:
        return self.home / "web"

    @property
    def releases_dir(self) -> Path:
        return self.web_dir / "releases"

    @property
    def current_link(self) -> Path:
        return self.web_dir / "current"

    @property
    def previous_link(self) -> Path:
        return self.web_dir / "previous"

    def _status_path(self, release_id: str) -> Path:
        name = release_id if release_id.startswith("web-") else f"web-{release_id}"
        return self.home / "state" / "deploy-runs" / f"{name}.json"

    def _write_status(self, result: DeployResult) -> None:
        write_deploy_status(self._status_path(result.release_id), result, now=self.clock())

    def render_plist(
        self,
        *,
        entry_script: Path,
        python_bin: Path | None = None,
        node_bin: Path | None = None,
        extra_path: str = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        extra_env: Mapping[str, str] | None = None,
        extra_args: Sequence[str] = (),
    ) -> bytes:
        interpreter = Path(sys.executable) if python_bin is None else python_bin
        return render_web_plist(
            host_home=self.home,
            user_home=self.user_home,
            entry_script=entry_script,
            python_bin=interpreter,
            label=self.label,
            web_port=self.port,
            gateway_port=self.gateway_port,
            bind_host=self.bind_host,
            node_bin=node_bin,
            extra_path=extra_path,
            extra_env=extra_env,
            extra_args=extra_args,
        )

    def stage(
        self,
        source: Path,
        *,
        release_id: str | None = None,
        sha: str | None = None,
        copy_source: bool = False,
    ) -> DeployResult:
        web_source = resolve_web_source(source)
        build_id = validate_web_release(web_source)
        chosen_id = format_release_id("web-", release_id=release_id, sha=sha, now=self.clock())
        release_dir = self.releases_dir / chosen_id
        if release_dir.exists():
            raise FileExistsError(f"Web release already exists: {release_dir}")
        release_dir.mkdir(parents=True, exist_ok=True)
        try:
            if copy_source:
                ignore = shutil.ignore_patterns(".git", ".turbo", ".DS_Store")
                _ = shutil.copytree(
                    web_source,
                    release_dir,
                    ignore=ignore,
                    symlinks=True,
                    dirs_exist_ok=True,
                )
            else:
                for entry in sorted(web_source.iterdir()):
                    (release_dir / entry.name).symlink_to(entry.resolve())
            _ = validate_web_release(release_dir)
        except Exception:
            shutil.rmtree(release_dir, ignore_errors=True)
            raise

        result = DeployResult(
            release_id=chosen_id,
            status="staged",
            current_target=str(cur) if (cur := read_symlink_target(self.current_link)) else None,
            previous_target=str(prev)
            if (prev := read_symlink_target(self.previous_link))
            else None,
            backup_dir=None,
            message=f"Staged web release {chosen_id} (BUILD_ID={build_id})",
        )
        self._write_status(result)
        return result

    def _restart_service(self) -> None:
        resolved_uid = os.geteuid() if self.uid is None else self.uid
        target = f"gui/{resolved_uid}/{self.label}"
        graceful_restart_launchd_service(
            target,
            run_subprocess=self.run_subprocess,
            sleep=self.sleep,
            monotonic=self.monotonic,
            graceful_timeout_s=self.graceful_timeout_s,
        )

    def _wait_healthy(self, timeout_s: float, *, poll_s: float = 0.25) -> bool:
        url = f"http://127.0.0.1:{self.port}/login"
        deadline = self.monotonic() + max(0.0, timeout_s)
        while True:
            if self.probe_url(url, 2.0):
                return True
            if self.monotonic() >= deadline:
                return False
            self.sleep(poll_s)

    def _spawn_detached_activate(self, release_id: str, *, health_timeout_s: float) -> DeployResult:
        cmd = [
            sys.executable,
            "-m",
            "scripts.host_ops.host_deploy.web_deploy",
            "activate",
            "--home",
            str(self.home.resolve()),
            "--user-home",
            str(self.user_home.resolve()),
            "--port",
            str(self.port),
            "--gateway-port",
            str(self.gateway_port),
            "--label",
            self.label,
            "--release",
            release_id,
            "--health-timeout-s",
            str(health_timeout_s),
        ]
        pid = self.spawn_detached(cmd, self.home / "logs" / f"deploy-web-{release_id}.log")
        scheduled = DeployResult(
            release_id=release_id,
            status="scheduled_detached",
            current_target=str(cur) if (cur := read_symlink_target(self.current_link)) else None,
            previous_target=str(prev)
            if (prev := read_symlink_target(self.previous_link))
            else None,
            backup_dir=None,
            message=f"Spawned detached web activation process pid={pid}",
        )
        self._write_status(scheduled)
        return scheduled

    def _rollback_failed_activation(
        self,
        release_id: str,
        prior_target: Path | None,
        prior_previous: Path | None,
        *,
        health_timeout_s: float,
        poll_s: float,
    ) -> None:
        if prior_target is not None:
            atomic_symlink(self.current_link, prior_target)
            if prior_previous is not None and prior_previous != prior_target:
                atomic_symlink(self.previous_link, prior_previous)
            try:
                self._restart_service()
                _ = self._wait_healthy(health_timeout_s, poll_s=poll_s)
            except Exception:
                _log.warning(
                    "Web rollback restart probe failed after restoring %s",
                    prior_target,
                    exc_info=True,
                )
        failed = DeployResult(
            release_id=release_id,
            status="rolled_back",
            current_target=str(prior_target) if prior_target else None,
            previous_target=str(prior_previous)
            if prior_previous
            else (str(prior_target) if prior_target else None),
            backup_dir=None,
            message=f"Web health probe failed for {release_id}; rolled back to previous release",
        )
        self._write_status(failed)
        raise RuntimeError(failed.message)

    def activate(
        self,
        release_id: str,
        *,
        health_timeout_s: float = 30.0,
        poll_s: float = 0.25,
        detached: bool = False,
    ) -> DeployResult:
        release_dir = (self.releases_dir / release_id).resolve()
        _ = validate_web_release(release_dir)

        if detached:
            return self._spawn_detached_activate(release_id, health_timeout_s=health_timeout_s)

        prior_target = read_symlink_target(self.current_link)
        prior_previous = read_symlink_target(self.previous_link)
        if prior_target is not None:
            atomic_symlink(self.previous_link, prior_target)
        atomic_symlink(self.current_link, release_dir)

        try:
            self._restart_service()
            healthy = self._wait_healthy(health_timeout_s, poll_s=poll_s)
        except Exception as exc:
            _log.warning("Web activation health check failed for %s: %s", release_id, exc)
            healthy = False

        if not healthy:
            self._rollback_failed_activation(
                release_id,
                prior_target,
                prior_previous,
                health_timeout_s=health_timeout_s,
                poll_s=poll_s,
            )

        active = DeployResult(
            release_id=release_id,
            status="active",
            current_target=str(release_dir),
            previous_target=str(prior_target) if prior_target else None,
            backup_dir=None,
            message=f"Activated web release {release_id}",
        )
        self._write_status(active)
        return active

    def rollback(self, *, health_timeout_s: float = 30.0, poll_s: float = 0.25) -> DeployResult:
        previous_target = read_symlink_target(self.previous_link)
        if previous_target is None or not previous_target.exists():
            raise FileNotFoundError(
                f"Previous web release link is missing or dangling: {self.previous_link}"
            )
        _ = validate_web_release(previous_target)
        prior_current = read_symlink_target(self.current_link)
        atomic_symlink(self.current_link, previous_target)
        if prior_current is not None and prior_current != previous_target:
            atomic_symlink(self.previous_link, prior_current)
        self._restart_service()
        if not self._wait_healthy(health_timeout_s, poll_s=poll_s):
            raise RuntimeError(
                f"Web health probe failed after rolling back to {previous_target.name}"
            )
        result = DeployResult(
            release_id=previous_target.name,
            status="rolled_back_manual",
            current_target=str(previous_target),
            previous_target=str(prior_current) if prior_current else None,
            backup_dir=None,
            message=f"Rolled back current web release to {previous_target.name}",
        )
        self._write_status(result)
        return result

    def prune(self, *, keep: int = 5, dry_run: bool = False) -> PruneResult:
        return prune_releases(
            self.releases_dir,
            current_link=self.current_link,
            previous_link=self.previous_link,
            keep=keep,
            dry_run=dry_run,
        )


def build_default_web_deployer(
    *,
    home: Path,
    user_home: Path,
    uid: int,
    port: int = 8290,
    gateway_port: int = 8280,
    bind_host: str = "127.0.0.1",
    label: str | None = None,
    node_name: str | None = None,
) -> WebDeployer:
    resolved_label = (
        label
        if label is not None
        else (web_plist_label(node_name) if node_name is not None else _DEFAULT_WEB_LABEL)
    )
    return WebDeployer(
        home=home.resolve(),
        user_home=user_home.resolve(),
        port=port,
        gateway_port=gateway_port,
        bind_host=bind_host,
        label=resolved_label,
        uid=uid,
    )


class _WebArgs(argparse.Namespace):
    command: str
    home: Path
    user_home: Path | None
    port: int
    gateway_port: int
    label: str | None
    release: str | None
    health_timeout_s: float
    detached: bool


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="Safe self-updating deploy/rollback tool for web.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    activate = subparsers.add_parser("activate")
    _ = activate.add_argument("--home", type=Path, default=Path.home() / ".meiva" / "host")
    _ = activate.add_argument("--user-home", type=Path, default=None)
    _ = activate.add_argument("--port", type=int, default=8290)
    _ = activate.add_argument("--gateway-port", type=int, default=8280)
    _ = activate.add_argument("--label", default=None)
    _ = activate.add_argument("--release", required=True)
    _ = activate.add_argument("--health-timeout-s", type=float, default=30.0)
    _ = activate.add_argument("--detached", action="store_true")

    args = _WebArgs()
    _ = parser.parse_args(list(argv), namespace=args)
    if args.release is None:
        raise ValueError("--release is required")
    deployer = build_default_web_deployer(
        home=args.home,
        user_home=(Path.home() if args.user_home is None else args.user_home),
        uid=os.geteuid(),
        port=args.port,
        gateway_port=args.gateway_port,
        label=args.label,
    )
    res = deployer.activate(
        args.release,
        health_timeout_s=args.health_timeout_s,
        detached=args.detached,
    )
    _ = sys.stdout.write(json.dumps(asdict(res), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
