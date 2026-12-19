from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Final

import httpx

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.host_bootstrap import DEFAULT_HOST_PORT, default_local_token_file

from .config import DEFAULT_EXTRA_PATH
from .contracts import (
    Clock,
    DeployResult,
    DetachedSpawner,
    HealthProbe,
    HostLayout,
    Monotonic,
    PruneResult,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    format_release_id,
)
from .fs_ops import (
    atomic_symlink,
    default_health_probe,
    default_probe_url,
    default_run_subprocess,
    default_spawn_detached,
    prune_releases,
    read_symlink_target,
    sqlite_backup,
    write_bytes_atomic,
    write_deploy_status,
)
from .launchd import graceful_restart_launchd_service, stop_launchd_agent
from .plist import render_host_plist

_log = logging.getLogger(__name__)
DEFAULT_HOST_LABEL: Final[str] = "com.meiva.agent-host"
PREFLIGHT_SCRIPT: Final[str] = (
    "import pathlib, sys; "
    "from services.agent_runner.agent_host.invocation.host_runtime.config import read_deploy_config; "
    "read_deploy_config(pathlib.Path(sys.argv[2]), home=pathlib.Path(sys.argv[1]))"
)


# The Agent registry tables belong to host_runtime's `registry_store.py`; this package cannot
# import host_runtime, and `test_host_registry.py` checks that both read the same Agents.
_REGISTRY_IMPORTED_SQL: Final[str] = (
    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_registry_documents'"
)
_REGISTRY_MARKER_SQL: Final[str] = (
    "SELECT 1 FROM host_registry_documents WHERE name = 'registry_import'"
)
_REGISTRY_ACTIVE_SQL: Final[str] = (
    "SELECT agent_uuid FROM host_agent_registry"
    " WHERE kind IN ('configured', 'managed') AND status = 'active' ORDER BY position"
)


class AgentRegistryMissingError(RuntimeError):
    """The home has neither an imported host.db registry nor a legacy host.json roster."""


def read_active_agent_ids(home: Path, config_path: Path) -> tuple[str, ...]:
    """The active local Agents: host.db's registry once imported, else a legacy host.json."""
    from base.db.sqlite.write import read_transaction

    database = home / "state" / "host.db"
    if database.is_file():
        with read_transaction(database, timeout_s=2.0) as conn:
            if (
                conn.execute(_REGISTRY_IMPORTED_SQL).fetchone() is not None
                and conn.execute(_REGISTRY_MARKER_SQL).fetchone() is not None
            ):
                rows = object_of(conn.execute(_REGISTRY_ACTIVE_SQL).fetchall)
                return tuple(_text_column(row) for row in _rows(rows))
    legacy = _legacy_active_agent_ids(config_path)
    if legacy is None:
        raise AgentRegistryMissingError(
            f"{database} has no Agent registry and {config_path} lists no agents;"
            " restore state/host.db or a host.json that lists them"
        )
    return legacy


def _rows(rows: object) -> list[object]:
    if not is_object_list(rows):
        raise TypeError("host_agent_registry returned no row list")
    return rows


def _text_column(row: object) -> str:
    if isinstance(row, tuple) and row and isinstance(row[0], str):
        return row[0]
    raise TypeError(f"host_agent_registry returned an invalid agent_uuid row: {row!r}")


def _legacy_active_agent_ids(config_path: Path) -> tuple[str, ...] | None:
    if not config_path.is_file():
        return None
    doc = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    if not is_object_dict(doc):
        raise ValueError(f"{config_path} is not a JSON object")
    raw_agents = doc.get("agents")
    if raw_agents is None:
        return None
    if not is_object_list(raw_agents):
        raise ValueError(f"{config_path} agents is not a list")
    ids: list[str] = []
    for entry in raw_agents:
        if is_object_dict(entry) and entry.get("activate", True):
            agent_id = entry.get("agent")
            if isinstance(agent_id, str) and agent_id:
                ids.append(agent_id)
    return tuple(ids)


def active_agent_dbs(home: Path, config_path: Path) -> list[Path]:
    agents_dir = home / "state" / "agents"
    if not agents_dir.is_dir():
        return []
    return sorted(
        candidate
        for agent_id in read_active_agent_ids(home, config_path)
        if (candidate := agents_dir / agent_id / "agent.db").is_file()
    )


def count_running_turns(home: Path, config_path: Path) -> int:
    from base.db.sqlite.write import read_transaction

    total = 0
    for db in active_agent_dbs(home, config_path):
        try:
            with read_transaction(db, timeout_s=2.0) as conn:
                row = object_of(
                    conn.execute(
                        "SELECT COUNT(*) FROM host_turns WHERE status = 'running'"
                    ).fetchone
                )
        except (OSError, SQLiteError):
            continue
        if (
            isinstance(row, tuple)
            and row
            and isinstance(row[0], int)
            and not isinstance(row[0], bool)
        ):
            total += row[0]
    return total


def run_backend_preflight(
    *,
    venv_python: Path,
    source_root: Path,
    home: Path,
    config_path: Path,
    user_home: Path,
    meiva_home: Path,
    path_env: str,
    run_subprocess: SubprocessRunner,
) -> None:
    resolved_source = source_root.resolve()
    env = {
        "PATH": path_env,
        "HOME": str(user_home.resolve()),
        "MEIVA_HOME": str(meiva_home),
        "PYTHONPATH": str(resolved_source),
    }
    code, output = run_subprocess(
        [
            str(venv_python),
            "-c",
            PREFLIGHT_SCRIPT,
            str(home.resolve()),
            str(config_path.resolve()),
        ],
        env,
        cwd=resolved_source,
    )
    if code != 0:
        raise RuntimeError(f"Release preflight failed (exit={code}): {output.strip()}")


def host_plist_path(layout: HostLayout, release_id: str) -> Path:
    """Where prepare leaves the host plist the staged release derived; activation installs it."""
    return layout.deploy_runs_dir / f"{release_id}.host.plist"


def run_host_preflight(
    *,
    venv_python: Path,
    release_dir: Path,
    home: Path,
    user_home: Path,
    meiva_home: Path,
    out: Path,
    path_env: str,
    run_subprocess: SubprocessRunner,
) -> None:
    """Derive the host plist into `out` using the staged release's own `host preflight`."""
    out.unlink(missing_ok=True)
    resolved_source = release_dir.resolve()
    env = {
        "PATH": path_env,
        "HOME": str(user_home.resolve()),
        "MEIVA_HOME": str(meiva_home),
        "PYTHONPATH": str(resolved_source),
    }
    code, output = run_subprocess(
        [
            str(venv_python),
            "-m",
            "scripts.host_ops.host_deploy",
            "host",
            "preflight",
            "--home",
            str(home.resolve()),
            "--out",
            str(out),
        ],
        env,
        cwd=resolved_source,
    )
    if code != 0:
        lines = [line for line in output.strip().splitlines() if line.strip()]
        raise RuntimeError(f"host preflight failed: {lines[-1] if lines else f'exit={code}'}")


@dataclass(slots=True)
class CoreHostDeployer:
    home: Path
    config_path: Path
    user_home: Path
    port: int
    clock: Clock
    monotonic: Monotonic
    sleep: Sleep
    uid: int
    browser_port: int | None = None
    label: str = DEFAULT_HOST_LABEL
    run_subprocess: SubprocessRunner = default_run_subprocess
    probe_url: UrlProbe = default_probe_url
    probe_health: HealthProbe | None = None
    spawn_detached: DetachedSpawner = default_spawn_detached
    graceful_timeout_s: float = 30.0
    path_env: str = DEFAULT_EXTRA_PATH
    python_executable: Path | None = None
    backup_host_db: bool = True
    darwin: bool = False
    stage_scope: Callable[[str], AbstractContextManager[dict[str, object]]] | None = None

    def _stage(self, name: str) -> AbstractContextManager[dict[str, object]]:
        return nullcontext({}) if self.stage_scope is None else self.stage_scope(name)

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
        write_deploy_status(self._status_path(result.release_id), result, now=self.clock())

    def render_plist(
        self,
        *,
        entry_script: Path,
        python_bin: Path | None = None,
        meiva_home: Path | None = None,
        extra_path: str = DEFAULT_EXTRA_PATH,
        extra_env: Mapping[str, str] | None = None,
        extra_args: Sequence[str] = (),
    ) -> bytes:
        interpreter = self.python_executable if python_bin is None else python_bin
        if interpreter is None:
            raise ValueError("python_bin is required")
        return render_host_plist(
            host_home=self.home,
            config_path=self.config_path,
            user_home=self.user_home,
            entry_script=entry_script,
            python_bin=interpreter,
            label=self.label,
            meiva_home=meiva_home,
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
        venv_path: Path | None = None,
        copy_source: bool = False,
    ) -> DeployResult:
        src = source.resolve()
        if not (
            src / "services" / "agent_runner" / "agent_host" / "invocation" / "host_runtime"
        ).is_dir():
            raise FileNotFoundError(f"Invalid Meiva source root: {src}")
        resolved_venv = (src / ".venv") if venv_path is None else venv_path.resolve()
        venv_python = resolved_venv / "bin" / "python"
        if not venv_python.exists():
            raise FileNotFoundError(f"Release virtualenv python not found: {venv_python}")

        chosen_id = format_release_id("rel-", release_id=release_id, sha=sha, now=self.clock())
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
            run_backend_preflight(
                venv_python=venv_python,
                source_root=staged_source,
                home=self.home,
                config_path=self.config_path,
                user_home=self.user_home,
                meiva_home=release_dir / ".preflight-meiva-home",
                path_env=self.path_env,
                run_subprocess=self.run_subprocess,
            )
        except Exception:
            shutil.rmtree(release_dir, ignore_errors=True)
            raise

        result = DeployResult(
            release_id=chosen_id,
            status="staged",
            current_target=str(target)
            if (target := read_symlink_target(self.current_link))
            else None,
            previous_target=str(prev)
            if (prev := read_symlink_target(self.previous_link))
            else None,
            backup_dir=None,
            message=f"Staged release {chosen_id} and passed preflight",
        )
        self._write_status(result)
        return result

    def _restart_service(
        self, release: Path | None = None, *, restart_running: bool = True
    ) -> None:
        target = f"gui/{self.uid}/{self.label}"
        plist = self.user_home / "Library" / "LaunchAgents" / f"{self.label}.plist"
        if release is not None:
            prepared = host_plist_path(HostLayout(self.home), release.name)
            if prepared.is_file():
                plist = prepared
        graceful_restart_launchd_service(
            target,
            run_subprocess=self.run_subprocess,
            sleep=self.sleep,
            monotonic=self.monotonic,
            graceful_timeout_s=self.graceful_timeout_s,
            phase=self._stage,
            unloaded_plist=plist,
            restart_running=restart_running,
        )

    def start(self, *, health_timeout_s: float = 30.0) -> None:
        """Start the installed host job and wait for its listeners."""
        self._restart_service(restart_running=False)
        if not self._wait_healthy(health_timeout_s):
            raise RuntimeError(f"Health probe failed for {self.label}")

    def stop(self) -> None:
        """Unload the installed host job and wait for its process to exit."""
        stop_launchd_agent(
            f"gui/{self.uid}/{self.label}",
            run_subprocess=self.run_subprocess,
            sleep=self.sleep,
            monotonic=self.monotonic,
            timeout_s=self.graceful_timeout_s,
        )

    def _wait_for_drain(self, timeout_s: float, *, poll_s: float = 0.5) -> None:
        deadline = self.monotonic() + max(0.0, timeout_s)
        while True:
            running = count_running_turns(self.home, self.config_path)
            if running == 0:
                return
            if self.monotonic() >= deadline:
                raise TimeoutError(f"Drain timeout exceeded with {running} active turn(s) running")
            self.sleep(poll_s)

    def _create_backups(self, release_id: str) -> Path:
        backup_dir = self.home / "state" / "backups" / release_id
        backup_dir.mkdir(parents=True, exist_ok=True)
        if self.config_path.is_file():
            _ = shutil.copy2(self.config_path, backup_dir / self.config_path.name)
        state_dir = self.home / "state"
        if self.backup_host_db:
            for name in ("host.db", "node.db", "runtime-overrides.sqlite3"):
                db = state_dir / name
                if db.is_file():
                    sqlite_backup(db, backup_dir / name, darwin=self.darwin)
            for agent_db in active_agent_dbs(self.home, self.config_path):
                rel = agent_db.relative_to(state_dir)
                sqlite_backup(agent_db, backup_dir / rel, darwin=self.darwin)
        return backup_dir

    def _probe_single_url(self, url: str, *, expected_sha: str | None) -> bool:
        if expected_sha is None:
            if self.probe_health is not None:
                ok, _sha = self.probe_health(url, 2.0)
                return ok
            return self.probe_url(url, 2.0)
        health_fn = default_health_probe if self.probe_health is None else self.probe_health
        ok, sha = health_fn(url, 2.0)
        return ok and sha == expected_sha

    def _wait_healthy(
        self,
        timeout_s: float,
        *,
        poll_s: float = 0.25,
        expected_sha: str | None = None,
    ) -> bool:
        urls = [f"http://127.0.0.1:{self.port}/healthz"]
        if self.browser_port is not None:
            urls.append(f"http://127.0.0.1:{self.browser_port}/healthz")
        deadline = self.monotonic() + max(0.0, timeout_s)
        while True:
            if all(self._probe_single_url(url, expected_sha=expected_sha) for url in urls):
                return True
            if self.monotonic() >= deadline:
                return False
            self.sleep(poll_s)

    def _spawn_detached_activate(
        self, release_id: str, *, drain_timeout_s: float, health_timeout_s: float, force: bool
    ) -> DeployResult:
        if self.python_executable is None:
            raise ValueError("python_executable is required for detached activation")
        cmd = [
            str(self.python_executable),
            "-m",
            "scripts.host_ops.host_deploy.node_deploy",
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
            current_target=str(cur) if (cur := read_symlink_target(self.current_link)) else None,
            previous_target=str(prev)
            if (prev := read_symlink_target(self.previous_link))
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
        prior_previous: Path | None,
        backup_dir: Path,
        *,
        health_timeout_s: float,
        poll_s: float,
        write_status: bool = True,
    ) -> None:
        if prior_target is not None:
            atomic_symlink(self.current_link, prior_target)
            if prior_previous is not None and prior_previous != prior_target:
                atomic_symlink(self.previous_link, prior_previous)
            try:
                self._restart_service(prior_target)
                _ = self._wait_healthy(health_timeout_s, poll_s=poll_s, expected_sha=None)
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
            previous_target=str(prior_previous)
            if prior_previous
            else (str(prior_target) if prior_target else None),
            backup_dir=str(backup_dir),
            message=f"Health probe failed for {release_id}; rolled back to previous release",
        )
        if write_status:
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
        expected_sha: str | None = None,
        write_status: bool = True,
    ) -> DeployResult:
        release_dir = (self.releases_dir / release_id).resolve()
        if (self.home / "deploy.git" / "HEAD").is_file() or not (release_dir / "source").exists():
            raise FileNotFoundError(f"Standalone staged release not found: {release_dir}")

        if detached:
            return self._spawn_detached_activate(
                release_id,
                drain_timeout_s=drain_timeout_s,
                health_timeout_s=health_timeout_s,
                force=force,
            )

        if not force:
            with self._stage("drain"):
                self._wait_for_drain(drain_timeout_s, poll_s=poll_s)

        with self._stage("backup"):
            backup_dir = self._create_backups(release_id)
        prior_target = read_symlink_target(self.current_link)
        prior_previous = read_symlink_target(self.previous_link)
        if prior_target is not None:
            atomic_symlink(self.previous_link, prior_target)
        atomic_symlink(self.current_link, release_dir)

        try:
            self._restart_service(release_dir)
            with self._stage("healthz") as healthz_meta:
                healthy = self._wait_healthy(
                    health_timeout_s, poll_s=poll_s, expected_sha=expected_sha
                )
                if not healthy:
                    healthz_meta["status"] = "failed"
        except Exception as exc:
            _log.warning("Activation health check failed for %s: %s", release_id, exc)
            healthy = False

        if not healthy:
            self._rollback_failed_activation(
                release_id,
                prior_target,
                prior_previous,
                backup_dir,
                health_timeout_s=health_timeout_s,
                poll_s=poll_s,
                write_status=write_status,
            )

        active = DeployResult(
            release_id=release_id,
            status="active",
            current_target=str(release_dir),
            previous_target=str(prior_target) if prior_target else None,
            backup_dir=str(backup_dir),
            message=f"Activated release {release_id}",
        )
        if write_status:
            self._write_status(active)
        return active

    def rollback(self, *, health_timeout_s: float = 30.0, poll_s: float = 0.25) -> DeployResult:
        if (self.home / "deploy.git" / "HEAD").is_file():
            raise RuntimeError("use host_deploy host rollback for this fleet host")
        previous_target = read_symlink_target(self.previous_link)
        if previous_target is None or not previous_target.exists():
            raise FileNotFoundError(
                f"Previous release link is missing or dangling: {self.previous_link}"
            )
        prior_current = read_symlink_target(self.current_link)
        atomic_symlink(self.current_link, previous_target)
        if prior_current is not None and prior_current != previous_target:
            atomic_symlink(self.previous_link, prior_current)
        self._restart_service(previous_target)
        if not self._wait_healthy(health_timeout_s, poll_s=poll_s, expected_sha=None):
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

    def prune(self, *, keep: int = 5, dry_run: bool = False) -> PruneResult:
        if not dry_run and (self.home / "deploy.git" / "HEAD").is_file():
            raise RuntimeError("fleet releases are pruned after a verified activation")
        return prune_releases(
            self.releases_dir,
            current_link=self.current_link,
            previous_link=self.previous_link,
            keep=keep,
            dry_run=dry_run,
        )


HttpPost = Callable[[str, Mapping[str, object], str | None, float], tuple[int, dict[str, object]]]


def default_http_post(
    url: str, body: Mapping[str, object], token: str | None, timeout_s: float
) -> tuple[int, dict[str, object]]:
    """POST JSON; HTTP error statuses are returned, connection failures raise OSError."""
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = httpx.post(url, json=dict(body), headers=headers, timeout=timeout_s)
    except httpx.HTTPError as exc:
        raise ConnectionError(str(exc)) from exc
    if response.status_code != 200:
        return response.status_code, {}
    parsed = object_of(json.loads, response.text or "{}")
    return 200, parsed if is_object_dict(parsed) else {}


def read_configured_token_file(config_path: Path) -> str | None:
    """The host config's `local_token_file`, or the home's conventional token file."""
    if not config_path.is_file():
        return None
    try:
        doc = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    configured = doc.get("local_token_file") if is_object_dict(doc) else None
    if isinstance(configured, str) and configured:
        return configured
    return str(default_local_token_file(config_path.parent))


# domain-owner-ok: the pre-rename token file name, read only by the cutover that renames it
LEGACY_LOCAL_TOKEN_FILE_NAME: Final[str] = "owner-local.token"  # noqa: S105 - a file name


@dataclass(frozen=True, slots=True)
class TokenFileStep:
    """What a token-file cutover step did; it names paths only, never the token."""

    action: str
    token_file: str
    copied: bool = False
    config_updated: bool = False
    legacy_removed: bool = False


def running_host_local_endpoint(config_path: Path) -> tuple[int, Path]:
    """The running host's local listener port and bearer token file, from either `host.json` shape.

    A full legacy file names `port` and `local_token_file`; a shrunk bootstrap names them only to
    differ from their conventions in `base.host.host_bootstrap`. Before `migrate_local_token_file`
    has run, a home may still hold only the pre-rename token file, which a running older release
    reads. A malformed `port` raises instead of guessing.
    """
    doc = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    if not is_object_dict(doc):
        raise ValueError(f"{config_path} is not a JSON object")
    port = doc.get("port", DEFAULT_HOST_PORT)
    if type(port) is not int or not 0 < port < 65536:
        raise ValueError(f"{config_path} has an invalid local listener port")
    home = config_path.parent
    token_file = Path(read_configured_token_file(config_path) or default_local_token_file(home))
    legacy = home / LEGACY_LOCAL_TOKEN_FILE_NAME
    if "local_token_file" not in doc and not token_file.exists() and legacy.is_file():
        token_file = legacy
    return port, token_file


def migrate_local_token_file(home: Path, config_path: Path) -> TokenFileStep:
    """Copy the pre-rename token file to the conventional name and point `host.json` at it.

    Runs before activation and is idempotent. The old file stays, so a rollback to a release
    that still reads it works; `finalize_local_token_file` removes it after the health check.
    """
    legacy, target = home / LEGACY_LOCAL_TOKEN_FILE_NAME, default_local_token_file(home)
    copied = False
    if legacy.is_file() and not target.exists():
        write_bytes_atomic(target, legacy.read_bytes(), mode=0o600)
        copied = True
    elif legacy.is_file() and target.read_bytes() != legacy.read_bytes():
        raise ValueError(f"{target} differs from {legacy}; reconcile the two token files by hand")
    if not target.is_file():
        raise FileNotFoundError(f"no host-local token file at {target} or {legacy}")
    doc = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    if not is_object_dict(doc):
        raise ValueError(f"{config_path} is not a JSON object")
    configured = doc.get("local_token_file")
    updated = isinstance(configured, str) and Path(configured) == legacy
    if updated:
        doc["local_token_file"] = str(target)
        text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        write_bytes_atomic(config_path, text.encode(), mode=config_path.stat().st_mode & 0o777)
    return TokenFileStep("migrate", str(target), copied=copied, config_updated=updated)


def finalize_local_token_file(home: Path, config_path: Path) -> TokenFileStep:
    """Delete the pre-rename token file once the release that reads the new one is healthy."""
    legacy, target = home / LEGACY_LOCAL_TOKEN_FILE_NAME, default_local_token_file(home)
    configured = read_configured_token_file(config_path)
    if configured is not None and Path(configured) == legacy:
        raise ValueError(f"{config_path} still names {legacy}; run `host token-file migrate`")
    if not target.is_file():
        raise FileNotFoundError(f"no host-local token file at {target}")
    removed = legacy.is_file()
    if removed:
        if legacy.read_bytes() != target.read_bytes():
            raise ValueError(
                f"{target} differs from {legacy}; reconcile the two token files by hand"
            )
        legacy.unlink()
    return TokenFileStep("finalize", str(target), legacy_removed=removed)


def read_local_token(config_path: Path, token_file: str | None) -> str | None:
    """The host-local bearer token, from an explicit file or the config's `local_token_file`."""
    configured = token_file or read_configured_token_file(config_path)
    path = Path(configured) if configured else None
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def create_activation_backups(
    home: Path, config_path: Path, release_id: str, *, backup_host_db: bool, darwin: bool
) -> Path:
    """Back up config and host-level DBs before activation."""
    state_dir = home / "state"
    backup_dir = state_dir / "backups" / release_id
    backup_dir.mkdir(parents=True, exist_ok=True)
    if config_path.is_file():
        _ = shutil.copy2(config_path, backup_dir / config_path.name)
    if backup_host_db:
        for name in ("host.db", "node.db", "runtime-overrides.sqlite3"):
            db = state_dir / name
            if db.is_file():
                sqlite_backup(db, backup_dir / name, darwin=darwin)
    return backup_dir
