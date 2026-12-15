from __future__ import annotations

import argparse
import json
import logging
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import httpx

from base.host.boundary.untyped import object_of

_log = logging.getLogger(__name__)
_DEFAULT_LABEL: Final[str] = "com.meiva.agent-host"
_PREFLIGHT_SCRIPT: Final[str] = (
    "import pathlib, sys; "
    "from services.agent_runner.agent_host.invocation.owner_runtime.config import read_config; "
    "read_config(pathlib.Path(sys.argv[2]), home=pathlib.Path(sys.argv[1]))"
)


@dataclass(frozen=True, slots=True)
class DeployResult:
    release_id: str
    status: str
    current_target: str | None
    previous_target: str | None
    backup_dir: str | None
    message: str


def _atomic_symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.parent / f".{link.name}.tmp.{os.getpid()}"
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    tmp.symlink_to(target)
    _ = tmp.replace(link)


def _read_symlink_target(link: Path) -> Path | None:
    if not link.is_symlink() and not link.exists():
        return None
    return link.resolve()


def _sqlite_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    src_uri = f"file:{source}?mode=ro"
    with (
        sqlite3.connect(src_uri, uri=True, timeout=5.0) as src_conn,
        sqlite3.connect(str(destination), timeout=5.0) as dst_conn,
    ):
        src_conn.backup(dst_conn)


def _count_running_turns(home: Path) -> int:
    agents_dir = home / "state" / "agents"
    if not agents_dir.is_dir():
        return 0
    total = 0
    for db in sorted(agents_dir.glob("*/agent.db")):
        uri = f"file:{db}?mode=ro"
        try:
            with sqlite3.connect(uri, uri=True, timeout=2.0) as conn:
                row = object_of(
                    conn.execute(
                        "SELECT COUNT(*) FROM owner_turns WHERE status = 'running'"
                    ).fetchone
                )
        except sqlite3.Error:
            continue
        if (
            isinstance(row, tuple)
            and row
            and isinstance(row[0], int)
            and not isinstance(row[0], bool)
        ):
            total += row[0]
    return total


def _default_run_subprocess(
    args: Sequence[str], env: dict[str, str] | None = None
) -> tuple[int, str]:
    completed = subprocess.run(  # noqa: S603 - explicit deployer binary args
        list(args),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode, output


def _default_probe_url(url: str, timeout_s: float = 2.0) -> bool:
    try:
        response = httpx.get(url, timeout=timeout_s, trust_env=False)
    except httpx.HTTPError:
        return False
    return 200 <= response.status_code < 300


def _default_spawn_detached(args: Sequence[str], log_path: Path) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log_file:
        proc = subprocess.Popen(  # noqa: S603 - explicit self-invocation CLI args
            list(args),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return int(proc.pid)


@dataclass(slots=True)
class NodeDeployer:
    home: Path
    config_path: Path
    user_home: Path
    port: int
    browser_port: int | None = None
    label: str = _DEFAULT_LABEL
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    run_subprocess: Callable[[Sequence[str], dict[str, str] | None], tuple[int, str]] = (
        _default_run_subprocess
    )
    probe_url: Callable[[str, float], bool] = _default_probe_url
    spawn_detached: Callable[[Sequence[str], Path], int] = _default_spawn_detached

    @property
    def releases_dir(self) -> Path:
        return self.home / "releases"

    @property
    def current_link(self) -> Path:
        return self.home / "current"

    @property
    def previous_link(self) -> Path:
        return self.home / "previous"

    def _status_path(self, release_id: str) -> Path:
        return self.home / "state" / "deploy-runs" / f"{release_id}.json"

    def _write_status(self, result: DeployResult) -> None:
        path = self._status_path(result.release_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "release_id": result.release_id,
            "status": result.status,
            "current_target": result.current_target,
            "previous_target": result.previous_target,
            "backup_dir": result.backup_dir,
            "message": result.message,
            "updated_at": self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }
        tmp = path.with_suffix(".tmp")
        _ = tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        _ = tmp.replace(path)

    def render_plist(
        self,
        *,
        entry_script: Path,
        python_bin: Path | None = None,
        extra_path: str = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    ) -> bytes:
        interpreter = str((python_bin or Path(sys.executable)).resolve())
        logs_dir = self.home.resolve() / "logs"
        payload: dict[str, object] = {
            "Label": self.label,
            "ProgramArguments": [
                interpreter,
                str(entry_script.resolve()),
                "--home",
                str(self.home.resolve()),
                "--config",
                str(self.config_path.resolve()),
            ],
            "KeepAlive": True,
            "RunAtLoad": True,
            "ThrottleInterval": 5,
            "ExitTimeOut": 30,
            "WorkingDirectory": str(self.home.resolve()),
            "StandardOutPath": str(logs_dir / "agent-host.out.log"),
            "StandardErrorPath": str(logs_dir / "agent-host.err.log"),
            "EnvironmentVariables": {
                "HOME": str(self.user_home.resolve()),
                "PATH": extra_path,
                "MEIVA_HOME": str(self.home.resolve()),
                "MEIVA_CONFIG_FETCH": "skip",
            },
        }
        return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)

    def stage(
        self,
        source: Path,
        *,
        release_id: str | None = None,
        venv_path: Path | None = None,
        copy_source: bool = False,
    ) -> DeployResult:
        src = source.resolve()
        if not (
            src / "services" / "agent_runner" / "agent_host" / "invocation" / "owner_runtime"
        ).is_dir():
            raise FileNotFoundError(f"Invalid Meiva source root: {src}")
        resolved_venv = (src / ".venv") if venv_path is None else venv_path.resolve()
        venv_python = resolved_venv / "bin" / "python"
        if not venv_python.exists():
            raise FileNotFoundError(f"Release virtualenv python not found: {venv_python}")

        chosen_id = release_id or self.clock().astimezone(UTC).strftime("rel-%Y%m%d-%H%M%SZ")
        release_dir = self.releases_dir / chosen_id
        if release_dir.exists():
            raise FileExistsError(f"Release already exists: {release_dir}")
        release_dir.mkdir(parents=True, exist_ok=True)
        staged_source = release_dir / "source"
        staged_venv = release_dir / ".venv"
        try:
            if copy_source:
                ignore = shutil.ignore_patterns(
                    ".git", ".venv", ".worktrees", "node_modules", "__pycache__"
                )
                _ = shutil.copytree(src, staged_source, ignore=ignore, symlinks=True)
            else:
                staged_source.symlink_to(src)
            staged_venv.symlink_to(resolved_venv)

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(self.user_home.resolve()),
                "MEIVA_HOME": str(release_dir / ".preflight-meiva-home"),
                "MEIVA_CONFIG_FETCH": "skip",
                "PYTHONPATH": str(staged_source.resolve()),
            }
            code, output = self.run_subprocess(
                [
                    str(venv_python),
                    "-c",
                    _PREFLIGHT_SCRIPT,
                    str(self.home.resolve()),
                    str(self.config_path.resolve()),
                ],
                env,
            )
            if code != 0:
                self._abort_preflight(code, output)
        except Exception:
            shutil.rmtree(release_dir, ignore_errors=True)
            raise

        result = DeployResult(
            release_id=chosen_id,
            status="staged",
            current_target=str(target)
            if (target := _read_symlink_target(self.current_link))
            else None,
            previous_target=str(prev)
            if (prev := _read_symlink_target(self.previous_link))
            else None,
            backup_dir=None,
            message=f"Staged release {chosen_id} and passed preflight",
        )
        self._write_status(result)
        return result

    @staticmethod
    def _abort_preflight(code: int, output: str) -> None:
        raise RuntimeError(f"Release preflight failed (exit={code}): {output.strip()}")

    def _restart_service(self) -> None:
        target = f"gui/{os.geteuid()}/{self.label}"
        code, output = self.run_subprocess(["launchctl", "kickstart", "-k", target], None)
        if code != 0:
            raise RuntimeError(f"launchctl kickstart failed for {target}: {output.strip()}")

    def _wait_for_drain(self, timeout_s: float, *, poll_s: float = 0.5) -> None:
        deadline = self.monotonic() + max(0.0, timeout_s)
        while True:
            running = _count_running_turns(self.home)
            if running == 0:
                return
            if self.monotonic() >= deadline:
                raise TimeoutError(f"Drain timeout exceeded with {running} active turn(s) running")
            self.sleep(poll_s)

    def _create_backups(self, release_id: str) -> Path:
        backup_dir = self.home / "state" / "backups" / release_id
        backup_dir.mkdir(parents=True, exist_ok=True)
        if self.config_path.is_file():
            _ = shutil.copy2(self.config_path, backup_dir / "node.json")
        state_dir = self.home / "state"
        for name in ("host.db", "node.db"):
            db = state_dir / name
            if db.is_file():
                _sqlite_backup(db, backup_dir / name)
        agents_dir = state_dir / "agents"
        if agents_dir.is_dir():
            for agent_db in sorted(agents_dir.glob("*/agent.db")):
                rel = agent_db.relative_to(state_dir)
                _sqlite_backup(agent_db, backup_dir / rel)
        return backup_dir

    def _wait_healthy(self, timeout_s: float, *, poll_s: float = 0.25) -> bool:
        urls = [f"http://127.0.0.1:{self.port}/healthz"]
        if self.browser_port is not None:
            urls.append(f"http://127.0.0.1:{self.browser_port}/healthz")
        deadline = self.monotonic() + max(0.0, timeout_s)
        while True:
            if all(self.probe_url(url, 2.0) for url in urls):
                return True
            if self.monotonic() >= deadline:
                return False
            self.sleep(poll_s)

    def _spawn_detached_activate(
        self, release_id: str, *, drain_timeout_s: float, health_timeout_s: float, force: bool
    ) -> DeployResult:
        cmd = [
            sys.executable,
            "-m",
            "scripts.host_ops.node_deploy",
            "activate",
            "--home",
            str(self.home.resolve()),
            "--config",
            str(self.config_path.resolve()),
            "--user-home",
            str(self.user_home.resolve()),
            "--port",
            str(self.port),
            "--label",
            self.label,
            "--release",
            release_id,
            "--drain-timeout-s",
            str(drain_timeout_s),
            "--health-timeout-s",
            str(health_timeout_s),
        ]
        if self.browser_port is not None:
            cmd.extend(["--browser-port", str(self.browser_port)])
        if force:
            cmd.append("--force")
        pid = self.spawn_detached(cmd, self.home / "logs" / f"deploy-{release_id}.log")
        scheduled = DeployResult(
            release_id=release_id,
            status="scheduled_detached",
            current_target=str(cur) if (cur := _read_symlink_target(self.current_link)) else None,
            previous_target=str(prev)
            if (prev := _read_symlink_target(self.previous_link))
            else None,
            backup_dir=None,
            message=f"Spawned detached activation process pid={pid}",
        )
        self._write_status(scheduled)
        return scheduled

    def _rollback_failed_activation(
        self,
        release_id: str,
        prior_target: Path | None,
        backup_dir: Path,
        *,
        health_timeout_s: float,
        poll_s: float,
    ) -> None:
        if prior_target is not None:
            _atomic_symlink(self.current_link, prior_target)
            try:
                self._restart_service()
                _ = self._wait_healthy(health_timeout_s, poll_s=poll_s)
            except Exception:
                _log.warning(
                    "Rollback restart probe failed after restoring %s",
                    prior_target,
                    exc_info=True,
                )
        failed = DeployResult(
            release_id=release_id,
            status="rolled_back",
            current_target=str(prior_target) if prior_target else None,
            previous_target=str(prior_target) if prior_target else None,
            backup_dir=str(backup_dir),
            message=f"Health probe failed for {release_id}; rolled back to previous release",
        )
        self._write_status(failed)
        raise RuntimeError(failed.message)

    def activate(
        self,
        release_id: str,
        *,
        drain_timeout_s: float = 120.0,
        health_timeout_s: float = 30.0,
        poll_s: float = 0.25,
        force: bool = False,
        detached: bool = False,
    ) -> DeployResult:
        release_dir = (self.releases_dir / release_id).resolve()
        if not (release_dir / "source").exists():
            raise FileNotFoundError(f"Staged release not found: {release_dir}")

        if detached:
            return self._spawn_detached_activate(
                release_id,
                drain_timeout_s=drain_timeout_s,
                health_timeout_s=health_timeout_s,
                force=force,
            )

        if not force:
            self._wait_for_drain(drain_timeout_s, poll_s=poll_s)

        backup_dir = self._create_backups(release_id)
        prior_target = _read_symlink_target(self.current_link)
        if prior_target is not None:
            _atomic_symlink(self.previous_link, prior_target)
        _atomic_symlink(self.current_link, release_dir)

        try:
            self._restart_service()
            healthy = self._wait_healthy(health_timeout_s, poll_s=poll_s)
        except Exception as exc:
            _log.warning("Activation health check failed for %s: %s", release_id, exc)
            healthy = False

        if not healthy:
            self._rollback_failed_activation(
                release_id,
                prior_target,
                backup_dir,
                health_timeout_s=health_timeout_s,
                poll_s=poll_s,
            )

        active = DeployResult(
            release_id=release_id,
            status="active",
            current_target=str(release_dir),
            previous_target=str(prior_target) if prior_target else None,
            backup_dir=str(backup_dir),
            message=f"Activated release {release_id}",
        )
        self._write_status(active)
        return active

    def rollback(self, *, health_timeout_s: float = 30.0, poll_s: float = 0.25) -> DeployResult:
        previous_target = _read_symlink_target(self.previous_link)
        if previous_target is None or not previous_target.exists():
            raise FileNotFoundError(
                f"Previous release link is missing or dangling: {self.previous_link}"
            )
        prior_current = _read_symlink_target(self.current_link)
        _atomic_symlink(self.current_link, previous_target)
        if prior_current is not None and prior_current != previous_target:
            _atomic_symlink(self.previous_link, prior_current)
        self._restart_service()
        if not self._wait_healthy(health_timeout_s, poll_s=poll_s):
            raise RuntimeError(f"Health probe failed after rolling back to {previous_target.name}")
        result = DeployResult(
            release_id=previous_target.name,
            status="rolled_back_manual",
            current_target=str(previous_target),
            previous_target=str(prior_current) if prior_current else None,
            backup_dir=None,
            message=f"Rolled back current release to {previous_target.name}",
        )
        self._write_status(result)
        return result


def build_default_deployer(
    *,
    home: Path,
    config: Path | None = None,
    user_home: Path | None = None,
    port: int = 18281,
    browser_port: int | None = None,
    label: str = _DEFAULT_LABEL,
) -> NodeDeployer:
    resolved_home = home.resolve()
    return NodeDeployer(
        home=resolved_home,
        config_path=(resolved_home / "node.json") if config is None else config.resolve(),
        user_home=(Path.home() if user_home is None else user_home).resolve(),
        port=port,
        browser_port=browser_port,
        label=label,
    )


def _add_common_flags(sub: argparse.ArgumentParser) -> None:
    _ = sub.add_argument("--home", type=Path, default=Path.home() / ".meiva" / "host")
    _ = sub.add_argument("--config", type=Path, default=None)
    _ = sub.add_argument("--user-home", type=Path, default=None)
    _ = sub.add_argument("--port", type=int, default=18281)
    _ = sub.add_argument("--browser-port", type=int, default=None)
    _ = sub.add_argument("--label", default=_DEFAULT_LABEL)


class _DeployArgs(argparse.Namespace):
    command: str
    home: Path
    config: Path | None
    user_home: Path | None
    port: int
    browser_port: int | None
    label: str
    entry_script: Path
    python_bin: Path | None
    source: Path
    release: str | None
    venv: Path | None
    copy_source: bool
    drain_timeout_s: float
    health_timeout_s: float
    force: bool
    detached: bool


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safe self-updating deploy/rollback tool for agent-host."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    render = subparsers.add_parser("render-plist")
    _add_common_flags(render)
    _ = render.add_argument(
        "--entry-script", type=Path, default=Path(__file__).with_name("node_entry.py")
    )
    _ = render.add_argument("--python-bin", type=Path, default=None)

    stage = subparsers.add_parser("stage")
    _add_common_flags(stage)
    _ = stage.add_argument("--source", type=Path, required=True)
    _ = stage.add_argument("--release", default=None)
    _ = stage.add_argument("--venv", type=Path, default=None)
    _ = stage.add_argument("--copy-source", action="store_true")

    activate = subparsers.add_parser("activate")
    _add_common_flags(activate)
    _ = activate.add_argument("--release", required=True)
    _ = activate.add_argument("--drain-timeout-s", type=float, default=120.0)
    _ = activate.add_argument("--health-timeout-s", type=float, default=30.0)
    _ = activate.add_argument("--force", action="store_true")
    _ = activate.add_argument("--detached", action="store_true")

    rollback = subparsers.add_parser("rollback")
    _add_common_flags(rollback)
    _ = rollback.add_argument("--health-timeout-s", type=float, default=30.0)

    args = _DeployArgs()
    _ = parser.parse_args(list(sys.argv[1:] if argv is None else argv), namespace=args)
    deployer = build_default_deployer(
        home=args.home,
        config=args.config,
        user_home=args.user_home,
        port=args.port,
        browser_port=args.browser_port,
        label=args.label,
    )
    if args.command == "render-plist":
        _ = sys.stdout.buffer.write(
            deployer.render_plist(entry_script=args.entry_script, python_bin=args.python_bin)
        )
        return 0
    if args.command == "stage":
        res = deployer.stage(
            args.source, release_id=args.release, venv_path=args.venv, copy_source=args.copy_source
        )
    elif args.command == "activate":
        if args.release is None:
            raise ValueError("--release is required")
        res = deployer.activate(
            args.release,
            drain_timeout_s=args.drain_timeout_s,
            health_timeout_s=args.health_timeout_s,
            force=args.force,
            detached=args.detached,
        )
    else:
        res = deployer.rollback(health_timeout_s=args.health_timeout_s)
    _ = sys.stdout.write(
        json.dumps(
            {
                "release_id": res.release_id,
                "status": res.status,
                "current_target": res.current_target,
                "previous_target": res.previous_target,
                "backup_dir": res.backup_dir,
                "message": res.message,
            },
            indent=2,
        )
        + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
