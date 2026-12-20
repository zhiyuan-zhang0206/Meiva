from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Final
from urllib.parse import urlsplit

import httpx

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.credentials import NO_CREDENTIALS, relative_credentials_path
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.host.host_bootstrap import DEFAULT_HOST_PORT, default_local_token_file
from base.host.system.process_supervisor import ProcessSupervisor, ServiceRef

from .config import DEFAULT_EXTRA_PATH, LocalDeployConfig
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
    write_bytes_atomic,
    write_deploy_status,
)
from .plist import make_unit_context, render_unit_content

_log = logging.getLogger(__name__)
DEFAULT_HOST_LABEL: Final[str] = "com.meiva.agent-host"
PREFLIGHT_SCRIPT: Final[str] = (
    "import pathlib, sys; "
    "from services.agent_runner.agent_host.invocation.host_runtime.config import read_bootstrap_config; "
    "read_bootstrap_config(pathlib.Path(sys.argv[2]), home=pathlib.Path(sys.argv[1]))"
)


# The Agent registry tables belong to the host.db schema owner; this package cannot import
# host_runtime, and `test_host_registry.py` checks that both read the same Agents.
_REGISTRY_MARKER_SQL: Final[str] = (
    "SELECT 1 FROM host_registry_documents WHERE name = 'registry_import'"
)
_REGISTRY_ACTIVE_SQL: Final[str] = (
    "SELECT agent_uuid FROM host_agent_registry"
    " WHERE kind IN ('configured', 'managed') AND status = 'active' ORDER BY position"
)


class AgentRegistryMissingError(RuntimeError):
    """The home's host.db has no seeded Agent registry."""


def read_active_agent_ids(home: Path) -> tuple[str, ...]:
    """The active local Agents from the seeded host.db registry."""
    from base.db.sqlite.schemas.host import HOST_DB

    database = home / "state" / "host.db"
    if database.is_file():
        with HOST_DB.read(database, timeout_s=2.0) as conn:
            if conn.execute(_REGISTRY_MARKER_SQL).fetchone() is not None:
                rows = object_of(conn.execute(_REGISTRY_ACTIVE_SQL).fetchall)
                return tuple(_text_column(row) for row in _rows(rows))
    raise AgentRegistryMissingError(f"{database} has no Agent registry; seed the host registry")


def _rows(rows: object) -> list[object]:
    if not is_object_list(rows):
        raise TypeError("host_agent_registry returned no row list")
    return rows


def _text_column(row: object) -> str:
    if isinstance(row, tuple) and row and isinstance(row[0], str):
        return row[0]
    raise TypeError(f"host_agent_registry returned an invalid agent_uuid row: {row!r}")


def active_agent_dbs(home: Path) -> list[Path]:
    agents_dir = home / "state" / "agents"
    if not agents_dir.is_dir():
        return []
    return sorted(
        candidate
        for agent_id in read_active_agent_ids(home)
        if (candidate := agents_dir / agent_id / "agent.db").is_file()
    )


def count_running_turns(home: Path) -> int:
    from base.db.sqlite.write import read_transaction

    total = 0
    for db in active_agent_dbs(home):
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
    network: Mapping[str, str] | None = None,
) -> None:
    resolved_source = source_root.resolve()
    env = process_environment(
        ProcessKind.DEPLOY_CHILD,
        environ={**os.environ, **(network or {}), "PATH": path_env},
        homes=ProcessHomes(user_home.resolve(), home.resolve(), meiva_home.resolve()),
        launch_facts={"PYTHONPATH": str(resolved_source)},
    )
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
    network: Mapping[str, str] | None = None,
) -> None:
    """Derive the host plist into `out` using the staged release's own `host preflight`."""
    out.unlink(missing_ok=True)
    resolved_source = release_dir.resolve()
    env = process_environment(
        ProcessKind.DEPLOY_CHILD,
        environ={**os.environ, **(network or {}), "PATH": path_env},
        homes=ProcessHomes(user_home.resolve(), home.resolve(), meiva_home.resolve()),
        launch_facts={"PYTHONPATH": str(resolved_source)},
    )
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
    supervisor: ProcessSupervisor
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
            inputs = read_deploy_host_inputs(self.config_path, home=self.home)
            run_backend_preflight(
                venv_python=venv_python,
                source_root=staged_source,
                home=self.home,
                config_path=self.config_path,
                user_home=self.user_home,
                meiva_home=release_dir / ".preflight-meiva-home",
                path_env=self.path_env,
                run_subprocess=self.run_subprocess,
                network=inputs.deploy.env,
            )
            context = make_unit_context(
                host_home=self.home,
                user_home=self.user_home,
                config_path=self.config_path,
                node=inputs.node,
                deploy=inputs.deploy,
                agents_dir=self.user_home.resolve() / "Library" / "LaunchAgents",
                credentials_file=inputs.credentials_file,
                credentials=NO_CREDENTIALS,
                memory_search_uri=inputs.memory_search_uri,
            )
            write_bytes_atomic(
                host_plist_path(HostLayout(self.home), chosen_id),
                render_unit_content("host", context),
                mode=0o600,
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
            message=f"Staged release {chosen_id} and passed preflight",
        )
        self._write_status(result)
        return result

    def _restart_service(
        self, release: Path | None = None, *, restart_running: bool = True
    ) -> None:
        service = ServiceRef(self.label, self.uid)
        plist = self.user_home / "Library" / "LaunchAgents" / f"{self.label}.plist"
        if release is not None:
            prepared = host_plist_path(HostLayout(self.home), release.name)
            if not prepared.is_file():
                raise FileNotFoundError(
                    f"No prepared host plist for release {release.name}: {prepared}"
                )
            plist = prepared
        if restart_running:
            self.supervisor.restart(
                service,
                timeout_s=self.graceful_timeout_s,
                unit_path=plist,
                phase=self._stage,
            )
        else:
            self.supervisor.start(service, unit_path=plist, phase=self._stage)

    def start(self, *, health_timeout_s: float = 30.0) -> None:
        """Start the installed host job and wait for its listeners."""
        self._restart_service(restart_running=False)
        if not self._wait_healthy(health_timeout_s):
            raise RuntimeError(f"Health probe failed for {self.label}")

    def stop(self) -> None:
        """Unload the installed host job and wait for its process to exit."""
        self.supervisor.stop(ServiceRef(self.label, self.uid), timeout_s=self.graceful_timeout_s)

    def _wait_for_drain(self, timeout_s: float, *, poll_s: float = 0.5) -> None:
        deadline = self.monotonic() + max(0.0, timeout_s)
        while True:
            running = count_running_turns(self.home)
            if running == 0:
                return
            if self.monotonic() >= deadline:
                raise TimeoutError(f"Drain timeout exceeded with {running} active turn(s) running")
            self.sleep(poll_s)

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
            "scripts.host_ops.host_deploy.cli",
            "host",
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
            message=f"Spawned detached activation process pid={pid}",
        )
        self._write_status(scheduled)
        return scheduled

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

        prior_target = read_symlink_target(self.current_link)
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
            failed = DeployResult(
                release_id=release_id,
                status="failed",
                current_target=str(release_dir),
                previous_target=str(prior_target) if prior_target else None,
                message=f"Health probe failed for {release_id}; the update stays where it stopped",
            )
            if write_status:
                self._write_status(failed)
            raise RuntimeError(failed.message)

        active = DeployResult(
            release_id=release_id,
            status="active",
            current_target=str(release_dir),
            previous_target=str(prior_target) if prior_target else None,
            message=f"Activated release {release_id}",
        )
        if write_status:
            self._write_status(active)
        return active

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
    try:
        parsed = object_of(json.loads, response.content)
    except ValueError:
        return response.status_code, {}
    return response.status_code, parsed if is_object_dict(parsed) else {}


def _configured_document(config_path: Path) -> dict[str, object] | None:
    if not config_path.is_file():
        return None
    try:
        parsed = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read host config {config_path}: {exc}") from None
    if not is_object_dict(parsed):
        raise ValueError(f"{config_path} is not a JSON object")
    return parsed


def read_configured_token_file(config_path: Path) -> str | None:
    """The host config's `local_token_file`, or the home's conventional token file."""
    doc = _configured_document(config_path)
    if doc is None:
        return None
    configured = doc.get("local_token_file")
    if isinstance(configured, str) and configured:
        return configured
    if configured is not None:
        raise ValueError(f"{config_path} local_token_file must be a non-empty path string")
    return str(default_local_token_file(config_path.parent))


def read_configured_credentials_file(config_path: Path, *, home: Path) -> str | None:
    """The absolute credentials file named by `host.json` `credentials_file`, or None."""
    doc = _configured_document(config_path)
    if doc is None:
        return None
    configured = doc.get("credentials_file")
    if configured is None:
        return None
    if not isinstance(configured, str) or not configured:
        raise ValueError(f"{config_path} credentials_file must be a relative path string")
    return str((home / relative_credentials_path(Path(configured))).resolve())


def read_configured_deploy(config_path: Path) -> LocalDeployConfig | None:
    """The validated deploy section of a host config, or None when it names none."""
    doc = _configured_document(config_path)
    if doc is None:
        return None
    deploy = doc.get("deploy")
    if deploy is None:
        return None
    if not is_object_dict(deploy):
        raise ValueError(f"{config_path} deploy must be a JSON object")
    return LocalDeployConfig.model_validate_json(json.dumps(deploy))


def read_configured_node(config_path: Path) -> str | None:
    """The node name in a host config, or None when the file does not name one."""
    doc = _configured_document(config_path)
    if doc is None:
        return None
    node = doc.get("node")
    if node is None:
        return None
    if not isinstance(node, str) or not node:
        raise ValueError(f"{config_path} node must be a non-empty string")
    return node


@dataclass(frozen=True, slots=True)
class DeployHostInputs:
    """The typed host values the deploy tooling reads from `host.json`."""

    node: str
    deploy: LocalDeployConfig
    credentials_file: Path | None
    memory_search_uri: str | None


def read_deploy_host_inputs(config_path: Path, *, home: Path) -> DeployHostInputs:
    """Read and validate the deploy owner inputs from one host.json; malformed input fails."""
    doc = _configured_document(config_path)
    if doc is None:
        raise ValueError(f"Host config does not exist: {config_path}")
    node = read_configured_node(config_path)
    if node is None:
        raise ValueError(f"{config_path} has no node name")
    deploy = read_configured_deploy(config_path)
    if deploy is None:
        raise ValueError(f"{config_path} has no deploy section")
    credentials = read_configured_credentials_file(config_path, home=home)
    memory_search_uri = doc.get("memory_search_uri")
    if memory_search_uri is not None:
        if not isinstance(memory_search_uri, str) or not memory_search_uri.strip():
            raise ValueError(f"{config_path} memory_search_uri must be a non-empty URL string")
        memory_search_uri = memory_search_uri.strip().rstrip("/")
        parsed = urlsplit(memory_search_uri)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"{config_path} memory_search_uri must be an http(s) URL")
    return DeployHostInputs(
        node=node,
        deploy=deploy,
        credentials_file=None if credentials is None else Path(credentials),
        memory_search_uri=memory_search_uri,
    )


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
    """The running host's local listener port and bearer token file from its `host.json` bootstrap.

    The bootstrap names `port` and `local_token_file` only to differ from their conventions in
    `base.host.host_bootstrap`. Before `migrate_local_token_file` has run, a home may still hold
    only the pre-rename token file, which a running older release reads. A malformed `port`
    raises instead of guessing.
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

    Runs before activation and is idempotent. The old file stays until
    `finalize_local_token_file` removes it after the health check.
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
